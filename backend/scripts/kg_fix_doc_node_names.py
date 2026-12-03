"""迁移遗留修复:document 类型图谱节点 uuid 名 → 文档文件名(幂等)。

背景(2026-12-01 常州外部文件库实证,与筑基侧 e21e88f7 同源):该库自
llm-modeler 迁移而来,918 个 document 类型节点沿用旧系统 uuid 实体名,
而 kg_documents.filename 是可读文件名——「编号_名称」式查询(如
JJF_纺织_105-2023_恒温水浴振荡器校准规范)在图谱上永远零命中,只能
全文兜底。studio 自有导入链路不看文件名(extract.j2 只喂 chunk_text),
不会产生该病;病灶唯一来源=迁移。

修复通道:store 官方 API,非手写变更 SQL——
  1. upsert_batch 建「文件名去扩展名」的 document 节点(旧 uuid 名进
     aliases,旧引用/查询经别名仍可命中);
  2. merge_entities 把 uuid 旧节点整体并入新节点(边 source/target 键、
     边 id、entity_refs、legacy extra 的同步全部由 store 既有代码完成)。

幂等:名字已与文件名归一结果一致的节点跳过;旧节点并入后即被删除,
重跑零操作。碰撞守卫:目标名已有非 document 节点时跳过并告警(人工定夺)。

用法:
  DATABASE_URL=postgresql://... python scripts/kg_fix_doc_node_names.py \
      [--execute] [--scope <kb_id>] [--limit N]
默认 dry-run:只列出将执行的映射与统计,不写库。

与源仓差异:本仓 graph 表在 knowledge_graph schema(表名 graph_nodes/
kg_documents,aliases/source_docs 为 TEXT[] 原生数组);upsert_batch 实体
必须带 normalized_name;merge_entities 的 canonical/fragment 传归一名。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))  # src 包可导入(同 import_graph_snapshot 惯例)

import psycopg  # noqa: E402

from sdk.graph_store import (  # noqa: E402
    PgGraphStore,
    normalize_name,
)

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


_KNOWN_EXTS = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".md", ".txt", ".html"}


def _stem(filename: str) -> str:
    """文件名去扩展名(仅已知文档后缀;防「GB 50057.2010」式版本号被误剥)。"""
    base = os.path.basename(filename or "").strip()
    if "." in base:
        head, _, tail = base.rpartition(".")
        if head and f".{tail.lower()}" in _KNOWN_EXTS:
            return head
    return base


def _candidates(conn, scope):
    """待修清单:document 节点 × 单一来源文档 × 名字与文件名归一结果不一致。"""
    sql = """
        SELECT n.scope, n.name, n.normalized_name, n.source_docs, n.aliases,
               n.description, d.id AS doc_id, d.filename
        FROM knowledge_graph.graph_nodes n
        JOIN LATERAL unnest(n.source_docs) AS sd(v) ON true
        JOIN knowledge_graph.kg_documents d
          ON d.id = sd.v AND d.kb_id = n.scope
        WHERE n.type = 'document'
          AND cardinality(n.source_docs) = 1
    """
    params = []
    if scope:
        sql += " AND n.scope = %s"
        params.append(scope)
    with conn.cursor() as cur:
        cur.execute(sql, params)
        cols = [d.name for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def _node_type_at(conn, scope, normalized):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT type FROM knowledge_graph.graph_nodes "
            "WHERE scope=%s AND normalized_name=%s",
            (scope, normalized),
        )
        row = cur.fetchone()
        return row[0] if row else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="执行修复(默认 dry-run)")
    parser.add_argument("--scope", default=None, help="限定知识库 kb_id(默认全库扫描)")
    parser.add_argument("--limit", type=int, default=None, help="最多处理多少个(冒烟用)")
    dsn = os.environ.get("DATABASE_URL") or os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        parser.error("需要 DATABASE_URL(或 TEST_DATABASE_URL)环境变量")
    if "+asyncpg" in dsn:  # psycopg 不认 SQLAlchemy 方言前缀
        dsn = dsn.replace("postgresql+asyncpg://", "postgresql://", 1)
    args = parser.parse_args()

    with psycopg.connect(dsn) as conn:
        rows = _candidates(conn, args.scope)

    plan, skip_done, skip_odd = [], [], []
    for r in rows:
        new_name = _stem(r["filename"])
        new_norm = normalize_name(new_name)
        if not new_name:
            skip_odd.append((r, "文件名为空"))
            continue
        if new_norm == r["normalized_name"]:
            skip_done.append(r)  # 已修过(幂等跳过)
            continue
        plan.append({**r, "new_name": new_name, "new_norm": new_norm})

    # 碰撞守卫放在执行前统一查(dry-run 也提示,便于预判)
    with psycopg.connect(dsn) as conn:
        for p in plan:
            existing_type = _node_type_at(conn, p["scope"], p["new_norm"])
            if existing_type is None:
                p["collision"] = None
            else:
                # 同型(document)碰撞=并入既有 document 节点,安全;异型=人工定夺
                p["collision"] = existing_type

    hard_collisions = [p for p in plan if p["collision"] not in (None, "document")]
    executable = [p for p in plan if p["collision"] is None]
    merge_only = [p for p in plan if p["collision"] == "document"]

    print(f"扫描 document 节点(单来源文档): {len(rows)} 个")
    print(f"  已一致(幂等跳过): {len(skip_done)}")
    print(
        f"  待改名: {len(plan)} (新建+并入 {len(executable)} / 并入既有 document {len(merge_only)})"
    )
    print(f"  碰撞跳过(目标名被非 document 实体占用,需人工定夺): {len(hard_collisions)}")
    print(f"  异常跳过: {len(skip_odd)}")
    for p in plan[:5]:
        print(f"  示例 {p['name'][:12]}… → {p['new_name']} (doc {p['doc_id'][:8]}…)")
    for p in hard_collisions[:5]:
        print(f"  ! 碰撞: {p['new_name']} 已被 type={p['collision']} 占用")

    if not args.execute:
        print("dry-run 结束,未写库。加 --execute 执行。")
        return 0

    if hard_collisions:
        print("存在硬碰撞,拒绝整体执行(先人工处理上述碰撞)。")
        return 2

    todo = (executable + merge_only)[: args.limit] if args.limit else executable + merge_only
    graph = PgGraphStore("knowledge_graph")
    done = 0
    for p in todo:
        # 1) 新名 document 节点(旧 uuid 名进 aliases;描述换真实文件名口径;
        #    本仓 upsert_batch 实体必须带 normalized_name)
        graph.upsert_batch(
            p["scope"],
            p["doc_id"],
            [
                {
                    "name": p["new_name"],
                    "normalized_name": p["new_norm"],
                    "type": "document",
                    "description": f"文档《{p['new_name']}》",
                    "aliases": [p["name"]],
                }
            ],
            [],
        )
        # 2) uuid 旧节点整体并入(边键/边id/引用/legacy extra 由 store 同步;
        #    本仓 merge_entities 的 canonical/fragment 传归一名)
        merged = graph.merge_entities(
            p["scope"], p["doc_id"],
            [{"canonical": p["new_norm"], "fragment": p["normalized_name"]}],
        )
        done += int((merged or {}).get("merged") or 0)  # 按实际并入数计,不按迭代数
        if done % 50 == 0:
            print(f"  进度 {done}/{len(todo)}")
    print(f"执行完成:改名并入 {done} 个节点。")

    # 事后核验:重扫应只剩「已一致」
    with psycopg.connect(dsn) as conn:
        left = _candidates(conn, args.scope)
    pending = [
        r for r in left if normalize_name(_stem(r["filename"])) not in ("", r["normalized_name"])
    ]
    print(f"复扫:剩余待修 {len(pending)}(应为 0;非 0=存在跳过项,对照上方统计)")
    return 0 if not pending else 1


if __name__ == "__main__":
    raise SystemExit(main())
