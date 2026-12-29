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
    p.add_argument("--click-mode", action="store_true",
                   help="record mouse clicks/inputs to clicks.jsonl for later click playback")
    p.add_argument("--click-values", action="store_true",
                   help="with --click-mode, also capture typed values in non-password fields")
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
    p.add_argument("--play-clicks", action="store_true",
                   help="play back recorded clicks.jsonl with a visible cursor")
    p.add_argument("--speed", type=float, default=1.0, help="click playback speed multiplier")
    p.add_argument("--live", action="store_true",
                   help="play clicks on the REAL website instead of the offline bundle replay")
    p.add_argument("--live-images", action="store_true",
                   help="fall back to the real network only for images missing from the bundle")
    p.add_argument("--live-assets", action="store_true",
                   help="fall back to the real CDN only for JS/CSS missing or empty (304) in the bundle")

    p = sub.add_parser("loadtest", help="replay recorded clicks with many virtual users (offline by default)")
    p.add_argument("--bundle", required=True)
    p.add_argument("--users", type=int, default=3)
    p.add_argument("--iterations", type=int, default=2)
    p.add_argument("--mode", choices=["replay", "live"], default="replay")
    p.add_argument("--speed", type=float, default=1.0)
    p.add_argument("--url", default="")
    p.add_argument("--report", default="")
    p.add_argument("--headed", action="store_true")

    p = sub.add_parser("scan", help="auto-crawl a site, recording each page as its own sub-session bundle")
    p.add_argument("--url", required=True)
    p.add_argument("--out", default="", help="output dir (default recordings/scan-<domain>-<timestamp>)")
    p.add_argument("--max-pages", type=int, default=20)
    p.add_argument("--max-depth", type=int, default=2)
    p.add_argument("--prefix", default="", help="prefix for sub-bundle filenames (web UI scans)")
    p.add_argument("--manifest", default="scan.json", help="manifest filename in the output dir")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--headed", action="store_true", help="show the browser while scanning")
    g.add_argument("--headless", action="store_true", default=True)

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
    p.add_argument("--click-mode", action="store_true",
                   help="inject click collector via the proxy and record clicks.jsonl")

    p = sub.add_parser("mitm", help="record via mitmproxy (any browser/app through the proxy)")
    p.add_argument("--bundle", required=True)
    p.add_argument("--listen-port", type=int, default=8080)
    p.add_argument("--ignore-hosts", default="",
                   help="regex of hosts to tunnel WITHOUT decrypting (login still not recorded for those)")
    p.add_argument("--click-mode", action="store_true",
                   help="inject click collector via the proxy and record clicks.jsonl")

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
    p.add_argument("--llm", action="store_true",
                   help="for --format playwright*: add LLM-suggested final assertions (needs RW_LLM_API_KEY)")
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
                              collector=not args.no_collector,
                              click_mode=args.click_mode,
                              click_values=args.click_values)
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
                                  localhost_port=None if (args.origin or args.live) else args.port,
                                  intercept=not args.live,
                                  live_images=args.live_images,
                                  live_assets=args.live_assets) as session:
            print(f"Browser replay เปิดที่ {session.start_url}")
            if args.live:
                print("โหมด LIVE: เล่นคลิกบนเว็บจริง (request ออกเน็ตจริง)")
            else:
                print("คลิกหน้าเว็บได้ตามปกติ ทุก request ถูกตอบจาก bundle ในเครื่อง (offline)")
            if args.play_clicks:
                results = session.play_clicks(speed=args.speed)
                if not results:
                    print("ไม่มี clicks.jsonl ใน bundle นี้ — บันทึกใหม่ด้วย --click-mode ก่อน")
                else:
                    ok = sum(1 for r in results if r.ok)
                    print(f"เล่นคลิก: {ok}/{len(results)} ขั้นสำเร็จ")
                    for r in results:
                        if not r.ok:
                            print(f"  ขั้น seq={r.seq} {r.type} ล้มเหลว: {r.error}")
            print("ปิดหน้าต่างเบราว์เซอร์หรือกด Ctrl+C เพื่อจบ")
            try:
                session.wait_until_closed(stop_file=stop_file)
            except KeyboardInterrupt:
                pass
            m = session.matcher
            print(f"ตอบจาก bundle: {m.served} รายการ, ไม่ตรง/ถูกบล็อก: {m.missed} รายการ")
            for u in sorted(m.unmatched)[:10]:
                print(f"  ไม่พบใน recording: {u}")
    elif args.cmd == "loadtest":
        import json as _json
        from recordweb.loadtest.runner import run_loadtest
        if args.mode == "live":
            print("WARNING: LIVE mode จะยิง request ไปเว็บจริง — ใช้กับเว็บ/ระบบของตัวเองเท่านั้น")
        try:
            report = run_loadtest(args.bundle, users=args.users, iterations=args.iterations,
                                  mode=args.mode, speed=args.speed,
                                  headless=not args.headed, url=args.url or None)
        except ValueError as exc:
            print(f"loadtest failed: {exc}", file=sys.stderr)
            return 2
        s = report["summary"]
        print(f"loadtest ({args.mode}): {s['ok']}/{s['total']} iterations ok, "
              f"error_rate={s['error_rate']}, p50={s['p50_ms']}ms p95={s['p95_ms']}ms max={s['max_ms']}ms")
        if args.report:
            Path(args.report).write_text(_json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"report: {args.report}")
        return 0 if s["failed"] == 0 else 1
    elif args.cmd == "scan":
        from datetime import datetime as _dt
        from recordweb.recorder.scanner import ScanConfig, reg_domain, scan_site
        from urllib.parse import urlsplit as _us
        out = args.out or ("recordings/scan-" + reg_domain(_us(args.url).hostname or "site")
                           + "-" + _dt.now().strftime("%Y%m%d-%H%M%S"))
        manifest = scan_site(ScanConfig(
            seed_url=args.url, out_dir=out, max_pages=args.max_pages,
            max_depth=args.max_depth, headed=args.headed,
            name_prefix=args.prefix, manifest_name=args.manifest))
        print(f"scan done: {manifest['scanned']}/{manifest['total']} pages ok -> {out}")
        print(f"manifest: {Path(out) / args.manifest}")
        return 0 if manifest["scanned"] else 1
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
        from recordweb.recorder.chrome_launcher import launch_chrome, navigate_via_cdp
        try:
            proc = launch_chrome(args.profile, port=args.port, url=args.url or None)
            if args.url:
                try:
                    navigate_via_cdp(args.port, args.url)
                except Exception:
                    print("เปิด URL ผ่าน CDP ไม่ได้ — ให้พิมพ์ URL เองในหน้าต่าง Chrome ที่เปิดขึ้น")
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
        from recordweb.recorder.chrome_launcher import launch_chrome, navigate_via_cdp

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
        if getattr(args, "click_mode", False):
            env["RW_CLICK_MODE"] = "1"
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
            if args.url:
                try:
                    navigate_via_cdp(9222, args.url)
                except Exception:
                    print("เปิด URL ผ่าน CDP ไม่ได้ — ให้พิมพ์ URL เองในหน้าต่าง Chrome ที่เปิดขึ้น")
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
        if getattr(args, "click_mode", False):
            env["RW_CLICK_MODE"] = "1"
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
                                                redacted=not args.raw, llm=args.llm)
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
