"""動作確認：stdioで起動し、指定の判断をしたつもりでread_documentを呼ぶ。"""
import asyncio, sys
from pathlib import Path
from mcp import types
from mcp.client.client import Client
from mcp.client.stdio import StdioServerParameters

ROOT = Path(__file__).resolve().parents[1]
asked = []

async def main(file, answer, mode):
    async def on_elicit(ctx, params):
        asked.append(params.message)
        print("--- フォーム ---\n" + params.message, "\n選択肢:", params.requested_schema.get("properties"))
        if answer in ("cancel", "decline", "渡さない"):
            return types.ElicitResult(action="decline" if answer == "渡さない" else answer)
        return types.ElicitResult(action="accept", content=({"how": answer} if "how" in params.requested_schema.get("properties", {}) else {}))
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], cwd=str(ROOT))
    async with Client(params, mode=mode, elicitation_callback=on_elicit) as c:
        r = await c.call_tool("read_document", {"path": str(ROOT / "samples" / file)})
        print("--- AIに渡る内容 ---\n" + r.content[0].text, "\nisError=", r.is_error, "form=", bool(asked))

asyncio.run(main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "auto"))
