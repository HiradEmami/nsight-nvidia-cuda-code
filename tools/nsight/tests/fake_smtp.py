# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A stand-in SMTP server on localhost for the notify tests: it speaks just enough SMTP (no
encryption, no login) to take a message, and keeps what it was sent.

    server = FakeSmtp()   # server.port, server.messages [{from, rcpt, data}]
    server.close()
"""
import socketserver
import threading


class FakeSmtp:
    def __init__(self, reject_rcpt=False):
        self.messages = []
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                w = self.wfile
                w.write(b"220 fake ESMTP\r\n")
                message, data, lines = {}, False, []
                while True:
                    line = self.rfile.readline()
                    if not line:
                        return
                    text = line.decode().rstrip("\r\n")
                    if data:
                        if text == ".":
                            data = False
                            message["data"] = "\n".join(lines)
                            outer.messages.append(message)
                            message, lines = {}, []
                            w.write(b"250 queued\r\n")
                        else:
                            lines.append(text)
                        continue
                    cmd = text.split()[0].upper() if text else ""
                    if cmd == "EHLO":
                        w.write(b"250-fake\r\n250 8BITMIME\r\n")
                    elif cmd == "MAIL":
                        message["from"] = text
                        w.write(b"250 ok\r\n")
                    elif cmd == "RCPT":
                        if reject_rcpt:
                            w.write(b"550 no such user\r\n")
                        else:
                            message["rcpt"] = text
                            w.write(b"250 ok\r\n")
                    elif cmd == "DATA":
                        data = True
                        w.write(b"354 go\r\n")
                    elif cmd == "QUIT":
                        w.write(b"221 bye\r\n")
                        return
                    else:
                        w.write(b"250 ok\r\n")

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
