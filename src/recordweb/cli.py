"""CLI: recordweb serve|record|replay|list|export"""
import argparse
import sys
from pathlib import Path

import uvicorn

from recordweb.bundle.reader import read_bundle
from recordweb.exporter.render import render_export


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="recordweb", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("serve", help="run the local web UI")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--recordings", default="recordings")

    p = sub.add_parser("record", help="open a browser and record a session")
    p.add_argument("--url", required=True)
    p.add_argument("--bundle", required=True)
    p.add_argument("--rrweb", action="store_true", help="also capture rrweb DOM session events")
    p.add_argument("--cdp", nargs="?", const="http://127.0.0.1:9222", default=None,
                   help="attach to a running Chrome via CDP (see `recordweb chrome`)")
    p.add_argument("--no-collector", action="store_true",
                   help="do not inject the in-page user-action collector (less detectable; no events.jsonl)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--headed", action="store_true", default=True)
    g.add_argument("--headless", action="store_true")

    p = sub.add_parser("replay", help="serve a bundle offline as a mock API")
    p.add_argument("bundle")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8766)
    p.add_argument("--strict-sequence", action="store_true")

    p = sub.add_parser("replay-browser", help="open the recorded site in a browser and click through it (offline)")
    p.add_argument("--bundle", required=True)
    p.add_argument("--url", default="")
    p.add_argument("--headless", action="store_true")
    p.add_argument("--port", type=int, default=8766, help="localhost replay port (default)")
    p.add_argument("--origin", action="store_true",
                   help="use the recorded origin URL instead of localhost")

    p = sub.add_parser("list", help="list recorded bundles")
    p.add_argument("--recordings", default="recordings")

    p = sub.add_parser("chrome", help="open a normal Chrome window with remote debugging (for --cdp attach)")
    p.add_argument("--profile", default="recordings/chrome-profile")
    p.add_argument("--port", type=int, default=9222)
    p.add_argument("--url", default="")

    p = sub.add_parser("mitm-chrome", help="one-shot: start mitmproxy + open a normal Chrome proxied through it")
    p.add_argument("--bundle", required=True)
    p.add_argument("--listen-port", type=int, default=8080)
    p.add_argument("--profile", default="recordings/chrome-profile")
    p.add_argument("--url", default="")
    p.add_argument("--ignore-hosts", default="")

    p = sub.add_parser("mitm", help="record via mitmproxy (any browser/app through the proxy)")
    p.add_argument("--bundle", required=True)
    p.add_argument("--listen-port", type=int, default=8080)
    p.add_argument("--ignore-hosts", default="",
                   help="regex of hosts to tunnel WITHOUT decrypting (login still not recorded for those)")

    p = sub.add_parser("encrypt", help="encrypt a bundle with a passphrase")
    p.add_argument("bundle")
    p.add_argument("--out", required=True)
    p.add_argument("--passphrase-env", default="RW_PASSPHRASE")

    p = sub.add_parser("decrypt", help="decrypt an encrypted bundle archive")
    p.add_argument("archive")
    p.add_argument("--out", required=True)
    p.add_argument("--passphrase-env", default="RW_PASSPHRASE")

    p = sub.add_parser("export", help="export a bundle or single entry")
    p.add_argument("bundle")
    p.add_argument("--format", required=True)
    p.add_argument("--seq", type=int)
    p.add_argument("--out")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--redacted", action="store_true", default=True)
    g.add_argument("--raw", action="store_true")

    args = ap.parse_args(argv)

    if args.cmd == "serve":
        from recordweb.server.app import create_app
        uvicorn.run(create_app(args.recordings), host=args.host, port=args.port)
    elif args.cmd == "record":
        from recordweb.recorder.playwright_recorder import RecorderSession
        rec = RecorderSession(Path(args.bundle), args.url, headed=not args.headless,
                              rrweb=args.rrweb, cdp_url=args.cdp,
                              collector=not args.no_collector)
        rec.start()
        print(f"Recording into {args.bundle} -- close the browser, press Enter via STOP file, or Ctrl+C to stop.")
        try:
            rec.wait_until_stopped()
        except KeyboardInterrupt:
            pass
        finally:
            rec.stop()
        print(f"Saved bundle: {args.bundle}")
    elif args.cmd == "replay":
        from recordweb.replay.mock_server import ReplayConfig, create_app
        cfg = ReplayConfig(strict_sequence=args.strict_sequence)
        uvicorn.run(create_app(args.bundle, cfg), host=args.host, port=args.port)
    elif args.cmd == "replay-browser":
        from recordweb.replay.browser_replay import BrowserReplaySession
        stop_file = Path(args.bundle) / "REPLAY_STOP"
        if stop_file.exists():
            stop_file.unlink()
        with BrowserReplaySession(args.bundle, start_url=args.url or None,
                                  headed=not args.headless,
                                  localhost_port=None if args.origin else args.port) as session:
            print(f"Browser replay เปิดที่ {session.start_url}")
            print("คลิกหน้าเว็บได้ตามปกติ ทุก request ถูกตอบจาก bundle ในเครื่อง (offline)")
            print("ปิดหน้าต่างเบราว์เซอร์หรือกด Ctrl+C เพื่อจบ")
            try:
                session.wait_until_closed(stop_file=stop_file)
            except KeyboardInterrupt:
                pass
            m = session.matcher
            print(f"ตอบจาก bundle: {m.served} รายการ, ไม่ตรง/ถูกบล็อก: {m.missed} รายการ")
            for u in sorted(m.unmatched)[:10]:
                print(f"  ไม่พบใน recording: {u}")
    elif args.cmd == "list":
        root = Path(args.recordings)
        if not root.exists():
            print("(no recordings dir yet)")
            return 0
        for d in sorted(root.iterdir()):
            if d.is_dir() and d.name.endswith(".record"):
                b = read_bundle(d)
                print(f"{d.name}  entries={b.manifest.get('stats', {}).get('entries', '?')}  {b.manifest.get('start_url', '')}")
    elif args.cmd == "chrome":
        from recordweb.recorder.chrome_launcher import launch_chrome
        try:
            proc = launch_chrome(args.profile, port=args.port, url=args.url or None)
        except FileNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"Chrome เปิดแล้ว (pid {proc.pid}) ที่ debugging port {args.port} profile: {args.profile}")
        print("login/ทำ flow ในหน้าต่างนั้น แล้วรัน:  recordweb record --cdp --url \"\" --bundle <dir>")
        print("หรือหยุดบันทึกจากเว็บ UI (ปุ่มหยุด) ได้เช่นกัน หน้าต่าง Chrome จะไม่ถูกปิด")
    elif args.cmd == "mitm-chrome":
        import os
        import shutil
        import subprocess
        import time
        from recordweb.recorder.chrome_launcher import launch_chrome

        candidate = Path(sys.executable).parent / ("mitmdump.exe" if os.name == "nt" else "mitmdump")
        mitmdump = shutil.which("mitmdump") or (str(candidate) if candidate.exists() else None)
        if not mitmdump:
            print("mitmproxy is not installed. Install with: pip install \"recordweb[mitm]\"", file=sys.stderr)
            return 2
        bundle = Path(args.bundle)
        bundle.mkdir(parents=True, exist_ok=True)
        stop_file = bundle / "STOP"
        if stop_file.exists():
            stop_file.unlink()
        addon = Path(__file__).parent / "recorder" / "mitm_addon.py"
        proxy = f"127.0.0.1:{args.listen_port}"
        mitm_cmd = [mitmdump, "-s", str(addon), "--listen-port", str(args.listen_port),
                    "--listen-host", "127.0.0.1"]
        if args.ignore_hosts:
            mitm_cmd += ["--ignore-hosts", args.ignore_hosts]
        env = {**os.environ, "RW_BUNDLE": str(bundle)}
        mitm_proc = subprocess.Popen(mitm_cmd, env=env)
        # Wait until mitmdump is actually listening before opening Chrome,
        # otherwise the first page load races the proxy and fails.
        import socket
        for _ in range(50):
            if mitm_proc.poll() is not None:
                break
            probe = socket.socket()
            try:
                if probe.connect_ex(("127.0.0.1", args.listen_port)) == 0:
                    break
            finally:
                probe.close()
            time.sleep(0.1)
        print(f"mitmproxy เริ่มแล้วที่ {proxy} -> บันทึกลง {bundle}")
        print("ครั้งแรกเท่านั้น: ติดตั้ง CA ของ mitmproxy (ดู README หัวข้อ MITM) ไม่งั้นเว็บ HTTPS จะขึ้นไม่ปลอดภัย")
        try:
            chrome = launch_chrome(args.profile, url=args.url or None, proxy_server=proxy)
            print(f"Chrome เปิดแล้ว (pid {chrome.pid}) — login/ทำ flow ในหน้าต่างนั้นได้เลย")
            print(f"เสร็จแล้วหยุดบันทึกด้วย: สร้างไฟล์ {stop_file} หรือกด Ctrl+C ที่นี่")
            while mitm_proc.poll() is None:
                if stop_file.exists():
                    break
                time.sleep(0.3)
        except KeyboardInterrupt:
            pass
        finally:
            if mitm_proc.poll() is None:
                mitm_proc.terminate()
                try:
                    mitm_proc.wait(timeout=10)
                except Exception:
                    mitm_proc.kill()
        print(f"หยุดบันทึกแล้ว bundle อยู่ที่ {bundle}")
    elif args.cmd == "mitm":
        import os
        import shutil
        import subprocess
        mitmdump = shutil.which("mitmdump")
        if not mitmdump:
            print("mitmproxy is not installed. Install with: pip install \"recordweb[mitm]\"", file=sys.stderr)
            return 2
        addon = Path(__file__).parent / "recorder" / "mitm_addon.py"
        env = {**os.environ, "RW_BUNDLE": str(Path(args.bundle))}
        print(f"mitmproxy listening on 127.0.0.1:{args.listen_port} -> {args.bundle}")
        print("Point your browser proxy at 127.0.0.1:%d and install the CA at http://mitm.it" % args.listen_port)
        cmd = [mitmdump, "-s", str(addon), "--listen-port", str(args.listen_port),
               "--listen-host", "127.0.0.1"]
        if args.ignore_hosts:
            cmd += ["--ignore-hosts", args.ignore_hosts]
        return subprocess.run(cmd, env=env).returncode
    elif args.cmd in ("encrypt", "decrypt"):
        import os
        from recordweb.bundle.crypto import decrypt_bundle, encrypt_bundle
        passphrase = os.environ.get(args.passphrase_env, "")
        if not passphrase:
            print(f"passphrase env var {args.passphrase_env} is empty", file=sys.stderr)
            return 2
        if args.cmd == "encrypt":
            encrypt_bundle(args.bundle, args.out, passphrase)
            print(f"Wrote {args.out}")
        else:
            out = decrypt_bundle(args.archive, args.out, passphrase)
            print(f"Restored to {out}")
    elif args.cmd == "export":
        bundle = read_bundle(args.bundle)
        try:
            data, _media, _name = render_export(bundle, args.format, seq=args.seq,
                                                redacted=not args.raw)
        except (ValueError, KeyError) as exc:
            print(f"export failed: {exc}", file=sys.stderr)
            return 2
        if args.out:
            Path(args.out).write_bytes(data)
            print(f"Wrote {args.out}")
        else:
            sys.stdout.buffer.write(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
