"""Export local AI CLI conversations for the current project into conversations/.

Supports three local CLI data sources:
  - OpenCode   : SQLite database ~/.local/share/opencode/opencode.db
  - Claude Code: JSONL transcripts under ~/.claude/projects/<project-encoded>/
  - Codex CLI  : JSONL rollouts under ~/.codex/sessions/**/rollout-*.jsonl

Each session is written to conversations/<tool>/<session_id>.md with a YAML
frontmatter block (tool, model, timestamps, token usage, parent link) followed
by a structured Markdown transcript. A global index.md is generated as the
entry point for AI-powered retrospectives.

Usage:
    python export_conversations.py [--project-dir <abs/path/to/project>] [--prune]

--project-dir 相对路径会 resolve 成绝对路径（"." 可用）；默认当前工作目录。
默认「并集」写入：只新增/覆盖本次导出的会话，未再导出的旧档保留——源会话存储会
剪枝（Claude 会删旧 transcript），严格替换会永久丢失已归档的历史。
仅在确知源数据完整（如已提交后再全量对账）时用 --prune 做严格替换。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_PROJECT = str(Path.cwd())
TOOL_NAMES = {
    "opencode": "OpenCode",
    "claude": "Claude Code",
    "codex": "Codex CLI",
}


@dataclass
class Msg:
    role: str
    timestamp: str
    text: str
    tool_calls: list[str] = field(default_factory=list)
    tool_results: list[str] = field(default_factory=list)


@dataclass
class Session:
    tool: str
    session_id: str
    title: str
    project: str
    model: str
    created_at: str
    updated_at: str
    tokens_input: int = 0
    tokens_output: int = 0
    cost: float = 0.0
    parent_id: str = ""
    thread_id: str = ""
    messages: list[Msg] = field(default_factory=list)


def _fmt_ts(ms: int | None) -> str:
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_iso(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return iso


def _norm_project(project: str) -> str:
    return project.replace("\\", "/").rstrip("/")


def _is_project(project: str, target: str) -> bool:
    p = _norm_project(project).lower()
    t = _norm_project(target).lower()
    return p == t or p.endswith("/" + t.split("/")[-1]) and t.split("/")[-1] in p


# 凭据脱敏：归档会被提交进仓库（可能公开），用户在会话里粘贴的密钥必须在落盘前替换。
# 覆盖项目侧密钥扫描（如 alphamill tools/check_secrets.py）的全部模式，
# 外加配置文件里常见的凭据字段。
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
        "[REDACTED:private-key]",
    ),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[^\n]*"), "[REDACTED:private-key]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[REDACTED:api-key]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"), "[REDACTED:github-token]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "[REDACTED:github-token]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED:aws-key]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "[REDACTED:google-key]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "[REDACTED:slack-token]"),
    # Google OAuth：授权码（用户粘贴进登录终端）、access token、refresh token
    (re.compile(r"(?<![A-Za-z0-9])4/0A[A-Za-z0-9_-]{20,}"), "[REDACTED:oauth-code]"),
    (re.compile(r"\bya29\.[A-Za-z0-9_-]{20,}"), "[REDACTED:google-token]"),
    (re.compile(r"(?<![A-Za-z0-9])1//0[A-Za-z0-9_-]{20,}"), "[REDACTED:google-token]"),
    # URL 查询参数里的访问令牌（如 dsh Web `?token=`、`&access_token=`）
    (
        re.compile(r"(?i)([?&](?:access_)?token=)(?!\[REDACTED)[A-Za-z0-9_.~-]{16,}"),
        r"\1[REDACTED:url-token]",
    ),
    (re.compile(rf"(?i)(bearer\s+){_UUID}"), r"\1[REDACTED:uuid]"),
    (re.compile(rf"(?i)(api[_-]?key\s*[\"']?\s*[:=]\s*[\"']?\s*){_UUID}"), r"\1[REDACTED:uuid]"),
    # 配置/环境变量里的凭据字段：值 ≥8 位且不像占位符（change-me、${VAR}、<...>、*** 之类保留）
    (
        re.compile(
            r"(?i)([\"']?(?:api[_-]?key|apikey|secret(?:[_-]?key)?|access[_-]?token|auth[_-]?token|password|passwd)"
            r"[\"']?\s*[:=]\s*[\"']?)(?!change-?me|\[REDACTED)"
            # 值：不以 - / $ / < / * 开头（`${VAR:-default}`、占位符），
            # 只含常见凭据字符、含数字、止于分隔符
            # （`os.getenv(...)` 这类代码片段后跟括号，不会命中）
            r"(?=[^\s\"',;]*\d)([A-Za-z0-9_!@#%^&+=/.~][A-Za-z0-9_!@#%^&*+=/.~-]{7,})(?=[\s\"',;]|$)"
        ),
        r"\1[REDACTED:credential]",
    ),
]


def redact_secrets(text: str) -> str:
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def _sanitize(s: str, limit: int = 2000) -> str:
    s = (s or "").strip()
    if len(s) > limit:
        s = s[:limit] + "\n…[truncated]"
    return s


def export_opencode(project: str, out_dir: Path) -> list[Session]:
    db = Path.home() / ".local/share/opencode/opencode.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    sessions: list[Session] = []
    rows = cur.execute(
        """SELECT id, title, directory, model, time_created, time_updated,
                  tokens_input, tokens_output, cost, parent_id
           FROM session WHERE directory LIKE ?""",
        (f"%{project.split('/')[-1]}%",),
    ).fetchall()

    for row in rows:
        if not _is_project(row["directory"], project):
            continue
        model = row["model"] or ""
        try:
            m = json.loads(model)
            model_disp = m.get("id", model)
        except (json.JSONDecodeError, TypeError):
            model_disp = model
        sess = Session(
            tool="opencode",
            session_id=row["id"],
            title=row["title"] or row["id"],
            project=row["directory"],
            model=model_disp,
            created_at=_fmt_ts(row["time_created"]),
            updated_at=_fmt_ts(row["time_updated"]),
            tokens_input=row["tokens_input"] or 0,
            tokens_output=row["tokens_output"] or 0,
            cost=row["cost"] or 0.0,
            parent_id=row["parent_id"] or "",
        )

        msg_rows = cur.execute(
            """SELECT id, time_created, data FROM message
               WHERE session_id = ? ORDER BY time_created, id""",
            (row["id"],),
        ).fetchall()
        for mrow in msg_rows:
            try:
                mdata = json.loads(mrow["data"])
            except (json.JSONDecodeError, TypeError):
                continue
            role = mdata.get("role", "unknown")
            ts = _fmt_ts(mrow["time_created"])
            msg = Msg(role=role, timestamp=ts, text="")

            part_rows = cur.execute(
                """SELECT data FROM part WHERE message_id = ? ORDER BY time_created, id""",
                (mrow["id"],),
            ).fetchall()
            for prow in part_rows:
                try:
                    p = json.loads(prow["data"])
                except (json.JSONDecodeError, TypeError):
                    continue
                ptype = p.get("type")
                if ptype == "text":
                    msg.text += (p.get("text") or "") + "\n"
                elif ptype == "reasoning":
                    msg.text += "\n> [reasoning] " + (p.get("text") or "").strip() + "\n"
                elif ptype == "tool":
                    tool = p.get("tool", "")
                    state = p.get("state", {})
                    status = state.get("status", "")
                    inp = state.get("input", {})
                    try:
                        inp_s = json.dumps(inp, ensure_ascii=False)
                    except (TypeError, ValueError):
                        inp_s = str(inp)
                    msg.tool_calls.append(f"{tool}({_sanitize(inp_s, 500)})")
                    if status and status != "running":
                        out = state.get("output", "")
                        if isinstance(out, (dict, list)):
                            try:
                                out = json.dumps(out, ensure_ascii=False)
                            except (TypeError, ValueError):
                                out = str(out)
                        if out:
                            msg.tool_results.append(_sanitize(str(out), 800))
            if msg.text or msg.tool_calls:
                sess.messages.append(msg)
        if sess.messages:
            sessions.append(sess)
    conn.close()
    return sessions


def _claude_project_dir(project: str) -> str:
    enc = _norm_project(project).replace(":", "-").replace("/", "-")
    return re.sub(r"[^A-Za-z0-9-]", "-", enc)


def export_claude(project: str, out_dir: Path) -> list[Session]:
    enc = _claude_project_dir(project)
    base = Path.home() / ".claude/projects" / enc
    if not base.is_dir():
        return []
    sessions: list[Session] = []
    for f in sorted(base.glob("*.jsonl")):
        sess_id = f.stem
        msgs: list[Msg] = []
        sess = Session(
            tool="claude",
            session_id=sess_id,
            title="",
            project=project,
            model="",
            created_at="",
            updated_at="",
        )
        with f.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                rtype = rec.get("type")
                ts = _fmt_iso(rec.get("timestamp"))
                if rtype == "user":
                    content = rec.get("message", {}).get("content")
                    msg = Msg(role="user", timestamp=ts, text=_claude_text(content))
                    if msg.text:
                        msgs.append(msg)
                elif rtype == "assistant":
                    message = rec.get("message", {})
                    content = message.get("content")
                    model = message.get("model", "")
                    if model and not sess.model:
                        sess.model = model
                    msg = Msg(role="assistant", timestamp=ts, text="", tool_calls=[])
                    text_parts, tool_calls = _claude_assistant(content)
                    msg.text = text_parts
                    msg.tool_calls = tool_calls
                    if msg.text or msg.tool_calls:
                        msgs.append(msg)
        if msgs:
            sess.messages = msgs
            sess.title = sess_id
            sess.updated_at = next((m.timestamp for m in reversed(msgs) if m.timestamp), "")
            sess.created_at = next((m.timestamp for m in msgs if m.timestamp), "")
            sess.updated_at = next((m.timestamp for m in reversed(msgs) if m.timestamp), "")
            sess.title = sess_id
            sessions.append(sess)
    return sessions


def _claude_text(content) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
        return "\n".join(parts).strip()
    return ""


def _claude_assistant(content) -> tuple[str, list[str]]:
    text = _claude_text(content)
    calls: list[str] = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = block.get("name", "")
                inp = block.get("input", {})
                try:
                    inp_s = json.dumps(inp, ensure_ascii=False)
                except (TypeError, ValueError):
                    inp_s = str(inp)
                calls.append(f"{name}({_sanitize(inp_s, 500)})")
    return text, calls


def export_codex(project: str, out_dir: Path) -> list[Session]:
    base = Path.home() / ".codex/sessions"
    if not base.is_dir():
        return []
    sessions: list[Session] = []
    for f in sorted(base.rglob("rollout-*.jsonl")):
        sess_meta = None
        with f.open(encoding="utf-8", errors="replace") as fh:
            first = fh.readline()
            try:
                rec = json.loads(first)
                if rec.get("type") == "session_meta":
                    sess_meta = rec.get("payload", {})
            except json.JSONDecodeError:
                sess_meta = None
        if not sess_meta:
            continue
        cwd = sess_meta.get("cwd", "")
        if not _is_project(cwd, project):
            continue
        thread_id = sess_meta.get("session_id") or ""
        sess = Session(
            tool="codex",
            session_id=f.stem,
            title=sess_meta.get("thread_name") or f.stem,
            project=cwd,
            model=sess_meta.get("model_provider", ""),
            created_at=_fmt_iso(sess_meta.get("timestamp")),
            updated_at="",
            thread_id=thread_id,
        )
        msgs: list[Msg] = []
        with f.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                rtype = rec.get("type")
                if rtype == "response_item":
                    payload = rec.get("payload", {})
                    if payload.get("type") != "message":
                        continue
                    role = payload.get("role", "")
                    if role == "developer":
                        continue
                    ts = _fmt_iso(rec.get("timestamp"))
                    content = payload.get("content", [])
                    text = _codex_text(content)
                    if text:
                        msgs.append(Msg(role=role, timestamp=ts, text=text))
        if msgs:
            sess.messages = msgs
            sess.created_at = next((m.timestamp for m in msgs if m.timestamp), "")
            sess.updated_at = next((m.timestamp for m in reversed(msgs) if m.timestamp), "")
            sessions.append(sess)
    return sessions


def _codex_text(content) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") in ("input_text", "output_text"):
                parts.append(block.get("text", ""))
        return "\n".join(parts).strip()
    return ""


def _yml(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(str(v), ensure_ascii=False)


def _render_session(sess: Session) -> str:
    fm = {
        "tool": sess.tool,
        "tool_name": TOOL_NAMES.get(sess.tool, sess.tool),
        "session_id": sess.session_id,
        "title": sess.title,
        "project": sess.project,
        "model": sess.model or "",
        "created_at": sess.created_at,
        "updated_at": sess.updated_at,
        "tokens_input": sess.tokens_input,
        "tokens_output": sess.tokens_output,
        "cost": round(sess.cost, 4),
    }
    if sess.parent_id:
        fm["parent_id"] = sess.parent_id
    if sess.thread_id:
        fm["thread_id"] = sess.thread_id
    header = ["---"]
    for k, v in fm.items():
        header.append(f"{k}: {_yml(v)}")
    header.append("---")
    header.append("")
    header.append(f"# {sess.title}")
    header.append("")
    for msg in sess.messages:
        ts = f" · {msg.timestamp}" if msg.timestamp else ""
        header.append(f"## {msg.role}{ts}")
        header.append("")
        for tc in msg.tool_calls:
            header.append(f"- **tool**: `{tc}`")
        if msg.tool_calls and msg.text:
            header.append("")
        if msg.text:
            header.append(msg.text.rstrip())
        for tr in msg.tool_results:
            header.append("")
            header.append("  <details><summary>tool output</summary>")
            header.append("")
            header.append("  ```text")
            header.append(tr)
            header.append("  ```")
            header.append("  </details>")
        header.append("")
    return "\n".join(header)


def _merge_tool_dir(tool_dir: Path, sessions: list[Session], prune: bool) -> tuple[int, int, int]:
    """返回 (新增, 更新, 未再导出档数)：默认并集保留旧档，prune 时删除。"""
    written = {f"{s.session_id}.md" for s in sessions}
    added = updated = 0
    for sess in sessions:
        path = tool_dir / f"{sess.session_id}.md"
        if path.exists():
            updated += 1
        else:
            added += 1
        path.write_text(redact_secrets(_render_session(sess)), encoding="utf-8")
    leftovers = [f for f in tool_dir.glob("*.md") if f.name not in written]
    if prune:
        for old in leftovers:
            old.unlink()
    return added, updated, len(leftovers)


def main() -> None:
    parser = argparse.ArgumentParser(description="Export AI CLI conversations")
    parser.add_argument("--project-dir", default=DEFAULT_PROJECT)
    parser.add_argument("--out", default="conversations")
    parser.add_argument(
        "--prune",
        action="store_true",
        help="严格替换：删除未再导出的旧会话档（源数据会剪枝时勿用，默认并集保留）",
    )
    args = parser.parse_args()

    project = _norm_project(str(Path(args.project_dir).expanduser().resolve()))
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"[project] {project}")

    all_sessions: list[Session] = []
    for tool, exporter in (
        ("opencode", export_opencode),
        ("claude", export_claude),
        ("codex", export_codex),
    ):
        tool_dir = out_dir / tool
        tool_dir.mkdir(parents=True, exist_ok=True)
        sessions = exporter(project, tool_dir)
        existing = len(list(tool_dir.glob("*.md")))
        if not sessions:
            print(
                f"[{tool}] exported 0 sessions"
                + (f" — 保留既有 {existing} 档（不清空）" if existing else "")
            )
            continue
        added, updated, leftovers = _merge_tool_dir(tool_dir, sessions, args.prune)
        all_sessions.extend(sessions)
        tail = (
            f"，清理 {leftovers} 档"
            if args.prune
            else (f"，保留旧档 {leftovers}" if leftovers else "")
        )
        print(f"[{tool}] exported {len(sessions)} sessions（新增 {added} / 更新 {updated}{tail}）")

    print(f"[done] total {len(all_sessions)} sessions in {out_dir}")
    print(
        "[hint] 重建视图: python tools/build_retrospective.py"
        " --conversations conversations --summary"
    )


if __name__ == "__main__":
    main()
