"""Exercise the shipped browser UI against temporary media and plans."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "review-ui"
sys.path.insert(0, str(ROOT))

import video_dedup as vd
from test_video_dedup import FingerprintTests


def main():
    os.environ["VIDEO_DEDUP_AUDIO_REVIEW_ENABLED"] = "false"
    os.environ["VIDEO_DEDUP_TEST_PYTHON"] = sys.executable
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        report_path, paths = FingerprintTests.write_three_group_report(root)
        report = vd.run_store.read_json(report_path)
        for index, color in enumerate(("blue", "green", "red")):
            first, second = paths[2 * index:2 * index + 2]
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s=64x48:r=3",
                "-t", "15", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(first),
            ], check=True)
            shutil.copyfile(first, second)
        for item, path in zip(report["files"], paths):
            stamp = path.stat()
            item.update(codec="h264", width=64, height=48, size_bytes=stamp.st_size, mtime_ns=stamp.st_mtime_ns)
        vd.run_store.write_json(report_path, report)
        state = vd.WebReviewState(
            report_path, root / "plan.json", {item["id"]: item for item in report["files"]},
            report["matches"], [], 1, [str(root)], 95,
        )
        handler = vd.make_web_review_handler(state, (UI / "bundle.html").read_bytes())
        with vd.http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/"
                for name in ("browser", "audio-review", "history"):
                    subprocess.run(["node", f"scripts/{name}-smoke.cjs", url], cwd=UI, check=True)
            finally:
                server.shutdown()
                thread.join()
    for name in ("operations", "shared-removal"):
        subprocess.run(["node", f"scripts/{name}-smoke.cjs"], cwd=UI, check=True)


if __name__ == "__main__":
    main()
