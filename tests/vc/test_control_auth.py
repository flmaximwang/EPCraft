"""The desktop control client authenticates each connection before issuing commands."""
import json
import socketserver
import threading

from epcraft.vc.control import Client, VCError


class _ControlHandler(socketserver.StreamRequestHandler):
    def handle(self):
        authenticated = False
        for line in self.rfile:
            request = json.loads(line)
            method = request["method"]
            self.server.methods.append(method)
            reply = {"id": request["id"], "ok": True, "result": {}}
            if not authenticated:
                if method == "auth" and request["params"].get("token") == self.server.token:
                    authenticated = True
                else:
                    reply.update(ok=False, error="authentication required")
            else:
                reply["result"] = {"method": method, "params": request["params"]}
            self.wfile.write((json.dumps(reply) + "\n").encode())
            if not reply["ok"]:
                return


def test_control_authenticates_each_connection_and_uses_desktop_file_commands(tmp_path, monkeypatch):
    token = "12" * 32
    token_file = tmp_path / "token"
    token_file.write_text(token + "\n", encoding="utf-8")
    monkeypatch.delenv("VECTORCRAFT_CONTROL_TOKEN", raising=False)
    monkeypatch.setenv("VECTORCRAFT_CONTROL_TOKEN_FILE", str(token_file))
    with socketserver.TCPServer(("127.0.0.1", 0), _ControlHandler) as server:
        server.token = token
        server.methods = []
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            client = Client(server.server_address[1], timeout=1)
            assert client.call("ui.inspect")["method"] == "ui.inspect"
            path = tmp_path / "test.vectorcraft"
            assert client.open(path)["method"] == "app.open"
            assert server.methods[-4:] == ["auth", "app.open", "auth", "ui.inspect"]

            monkeypatch.setenv("VECTORCRAFT_CONTROL_TOKEN", "34" * 32)
            try:
                Client(server.server_address[1], timeout=1).call("ui.inspect")
            except VCError as error:
                assert "认证" in str(error)
                assert server.token not in str(error)
            else:
                raise AssertionError("an invalid token authenticated")
            assert server.methods[-1] == "auth"
        finally:
            server.shutdown()
            worker.join()
