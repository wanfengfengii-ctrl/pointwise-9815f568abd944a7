import argparse

from session.runtime import create_server


def main():
    parser = argparse.ArgumentParser(description="Start the touch gallery API")
    parser.add_argument("--host", choices=("127.0.0.1",), required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", default="gallery.sqlite3")
    args = parser.parse_args()
    with create_server(args.db, args.port) as server:
        handler = server.RequestHandlerClass

        class ReadyHandler(handler):
            def do_GET(self):
                if self.path == "/health":
                    self._send(200, {"status": "ready"})
                else:
                    super().do_GET()

        server.RequestHandlerClass = ReadyHandler
        print(f"Listening on http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return


if __name__ == "__main__":
    main()
