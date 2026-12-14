from __future__ import annotations

import concurrent.futures
import io
import json
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import httpx
from PIL import Image, ImageDraw


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * pct))))
    return round(ordered[idx], 2)


def wait_task(client: httpx.Client, task_id: str, timeout_sec: float = 25.0) -> tuple[dict, float]:
    t0 = time.perf_counter()
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        r = client.get(f"/api/v1/tasks/{task_id}")
        r.raise_for_status()
        data = r.json()
        if data["status"] in {"completed", "failed"}:
            return data, round((time.perf_counter() - t0) * 1000, 1)
        time.sleep(0.15)
    raise TimeoutError(f"等待异步任务超时: {task_id}")


def generate_real_mp4(out_mp4: Path, work_dir: Path) -> bool:
    """用真实 ffmpeg 合成 10 秒带声音的真 MP4：前 6 秒静止画面 A + 后 4 秒切换画面 B + 真实双频音轨。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False

    img_a = work_dir / "scene_a.png"
    img_b = work_dir / "scene_b.png"

    im_a = Image.new("RGB", (320, 240), color=(240, 245, 255))
    da = ImageDraw.Draw(im_a)
    da.rectangle([20, 30, 150, 210], fill=(30, 90, 220))
    da.line([0, 0, 320, 240], fill=(10, 10, 10), width=6)
    im_a.save(img_a)

    im_b = Image.new("RGB", (320, 240), color=(25, 20, 30))
    db = ImageDraw.Draw(im_b)
    db.ellipse([100, 30, 290, 210], fill=(235, 180, 30))
    db.rectangle([15, 140, 110, 225], fill=(220, 45, 65))
    im_b.save(img_b)

    seg_a = work_dir / "seg_a.mp4"
    seg_b = work_dir / "seg_b.mp4"
    concat_txt = work_dir / "concat.txt"

    subprocess.run(
        [
            ffmpeg, "-y", "-loop", "1", "-t", "6", "-i", str(img_a),
            "-f", "lavfi", "-t", "6", "-i", "sine=frequency=440:sample_rate=16000",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(seg_a),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            ffmpeg, "-y", "-loop", "1", "-t", "4", "-i", str(img_b),
            "-f", "lavfi", "-t", "4", "-i", "sine=frequency=660:sample_rate=16000",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(seg_b),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    concat_txt.write_text(f"file '{seg_a}'\nfile '{seg_b}'\n", encoding="utf-8")
    subprocess.run(
        [
            ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt),
            "-c", "copy", str(out_mp4),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return out_mp4.is_file()


def main() -> None:
    base_url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
    print(f"🚀 OpenGuard 全模态端到端量化评测 -> {base_url}\n")

    checks: list[tuple[str, bool, str]] = []
    video_saving_pct: float | None = None
    async_latencies: dict[str, float] = {}

    with httpx.Client(base_url=base_url, timeout=30.0) as client, tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        # 0. 确保加载标准示例规则（避免之前测试改过规则影响基准对比）
        rules_candidates = [
            Path(__file__).resolve().parent / "configs" / "rules.example.json",
            Path(__file__).resolve().parents[1] / "configs" / "rules.example.json",
            Path("/app/configs/rules.example.json"),
        ]
        rules_path = next((p for p in rules_candidates if p.is_file()), None)
        if rules_path is not None:
            rules_json = json.loads(rules_path.read_text(encoding="utf-8"))
            rules_json["version"] = f"bench-{int(time.time())}"
            client.post("/api/v1/rules/reload", json=rules_json).raise_for_status()
            time.sleep(0.6)  # 等待 Kafka audit.rules.sync 广播同步到所有独立 Worker

        # 1. 文字 & 对抗 & 白名单（4 个用例）
        text_cases = [
            ("正常中文文本放行", {"title": "周末去公园散步风景真美"}, "pass"),
            ("插符+空格对抗高危词拦截", {"title": "福利：测 ★ 试 - 高 _ 危 ♥ 词"}, "block"),
            ("Emoji暗语(➕🛰️)L0->L2拦截", {"title": "完整资料私聊 ➕🛰️ ①②③"}, "block"),
            ("官方反诈白名单防误杀", {"title": "官方反诈提醒：请警惕包含测试高危词的骗局"}, "pass"),
        ]
        for name, payload, expected in text_cases:
            t0 = time.perf_counter()
            r = client.post("/api/v1/moderate/sync", json={"payload": payload}).json()
            ms = round((time.perf_counter() - t0) * 1000, 1)
            actual = r["report"]["action"]
            ok = actual == expected
            checks.append((name, ok, f"action={actual} stages={r['report']['stages_executed']} ({ms}ms)"))

        # 2. 真图片 + 人审飞轮一键入黑库 + 缩放压图抗对抗反杀
        img_png = tmp_path / "poster.png"
        im = Image.new("RGB", (260, 180), color=(245, 245, 245))
        draw = ImageDraw.Draw(im)
        draw.rectangle([20, 20, 120, 160], fill=(20, 80, 210))
        draw.ellipse([140, 30, 240, 150], fill=(220, 50, 60))
        im.save(img_png, format="PNG")

        up1 = client.post(
            "/api/v1/moderate/upload",
            files={"file": ("poster.png", img_png.read_bytes(), "image/png")},
            data={"scene": "public_feed", "async_mode": "false"},
        ).json()
        checks.append(("真PNG原图初审放行", up1["report"]["action"] == "pass", f"dhash={up1['report']['asset_tree']['metadata'].get('dhash')}"))

        rev = client.post(
            f"/api/v1/tasks/{up1['task_id']}/review",
            json={"decision": "block", "reviewer_note": "压测黑库图", "add_media_to_blacklist": True},
        ).json()
        time.sleep(0.5)  # 等 Kafka 广播同步黑库到 Worker

        buf_jpg = io.BytesIO()
        im.resize((160, 110)).save(buf_jpg, format="JPEG", quality=40)
        up2 = client.post(
            "/api/v1/moderate/upload",
            files={"file": ("evaded.jpg", buf_jpg.getvalue(), "image/jpeg")},
            data={"scene": "public_feed", "async_mode": "false"},
        ).json()
        hit_cat = up2["report"]["hits"][0]["category"] if up2["report"]["hits"] else "none"
        checks.append(("缩放+低质JPG改图被dHash反杀", up2["report"]["action"] == "block" and hit_cat == "similar_blacklisted_image", f"cat={hit_cat} added_dhash={rev['added_dhashes']}"))

        # 3. 真 CSV 表格（Kafka audit.fast -> worker-fast）
        csv_bytes = (
            "user,comment\nalice,天气不错\nbob,暗藏 测★试-高_危词\n"
        ).encode("utf-8-sig")
        csv_sub = client.post(
            "/api/v1/moderate/upload",
            files={"file": ("comments.csv", csv_bytes, "text/csv")},
            data={"scene": "public_feed", "async_mode": "true"},
        ).json()
        csv_res, csv_ms = wait_task(client, csv_sub["task_id"])
        async_latencies["CSV (audit.fast -> worker-fast)"] = csv_ms
        csv_path = csv_res["report"]["hits"][0]["source_path"] if csv_res.get("report") and csv_res["report"]["hits"] else ""
        checks.append(("真CSV表格异步审+行级定位", csv_res["action"] == "block" and csv_path == "$#row[1].comment", f"path={csv_path} ({csv_ms}ms)"))

        # 4. 真音频 WAV（Kafka audit.heavy -> worker-heavy）
        wav_path = tmp_path / "sample.wav"
        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(struct.pack("<" + "h" * 24000, *([0] * 24000)))
        wav_sub = client.post(
            "/api/v1/moderate/upload",
            files={"file": ("sample.wav", wav_path.read_bytes(), "audio/wav")},
            data={"scene": "public_feed", "async_mode": "true"},
        ).json()
        wav_res, wav_ms = wait_task(client, wav_sub["task_id"])
        async_latencies["WAV 1.5s音频 (audit.heavy -> worker-heavy)"] = wav_ms
        w_meta = wav_res["report"]["asset_tree"]["metadata"]
        checks.append(("真WAV音频异步探测(16kHz/1.5s)", wav_res["status"] == "completed" and w_meta.get("duration_sec") == 1.5, f"rate={w_meta.get('sample_rate')} dur={w_meta.get('duration_sec')}s ({wav_ms}ms)"))

        # 5. 真 10 秒双场景 MP4 视频（Kafka audit.heavy -> worker-heavy + FFmpeg 去重抽帧 + 剥音轨）
        mp4_path = tmp_path / "real_10s.mp4"
        if generate_real_mp4(mp4_path, tmp_path):
            mp4_sub = client.post(
                "/api/v1/moderate/upload",
                files={"file": ("real_10s.mp4", mp4_path.read_bytes(), "video/mp4")},
                data={"scene": "public_feed", "async_mode": "true"},
            ).json()
            mp4_res, mp4_ms = wait_task(client, mp4_sub["task_id"])
            async_latencies["MP4 10s双场景真视频 (audit.heavy -> worker-heavy)"] = mp4_ms
            v_tree = mp4_res["report"]["asset_tree"]
            v_meta = v_tree["metadata"]
            extracted = int(v_meta.get("frames_extracted", 0))
            kept = int(v_meta.get("frames_kept", 0))
            deduped = int(v_meta.get("frames_deduplicated", 0))
            has_audio_child = any(c["source_path"].endswith("#audio_track") for c in v_tree.get("children", []))
            video_saving_pct = round((deduped / extracted) * 100, 1) if extracted else 0.0
            checks.append((
                "真MP4视频FFmpeg抽帧去重+剥音轨",
                mp4_res["status"] == "completed" and deduped >= 2 and has_audio_child,
                f"抽帧{extracted}->保留{kept}(省{video_saving_pct}%) + 音轨={has_audio_child} ({mp4_ms}ms)",
            ))

        # 6. 并发性能量化压测：100 次混合请求（20 条独立文本冷审 + 80 次热点重复文本缓存命中）
        cold_latencies: list[float] = []
        warm_latencies: list[float] = []
        run_tag = int(time.time())
        unique_texts = [f"压测并发评论_{run_tag}_{i:03d}_今天天气真好" for i in range(20)]

        with httpx.Client(
            base_url=base_url,
            timeout=15.0,
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=16),
        ) as bench_client:
            def _send_one(text: str) -> tuple[float, bool]:
                t0 = time.perf_counter()
                r = bench_client.post("/api/v1/moderate/sync", json={"payload": text})
                r.raise_for_status()
                return (time.perf_counter() - t0) * 1000, bool(r.json()["report"]["cache_hit"])

            t_bench_0 = time.perf_counter()
            # 阶段 A：20 条冷请求（8 并发），全部写入缓存；阶段 B：80 条热点重复请求（8 并发）
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                for ms, is_hit in pool.map(_send_one, unique_texts):
                    (warm_latencies if is_hit else cold_latencies).append(ms)
                for ms, is_hit in pool.map(_send_one, unique_texts * 4):
                    (warm_latencies if is_hit else cold_latencies).append(ms)
            bench_total_sec = time.perf_counter() - t_bench_0
            qps = round(100 / bench_total_sec, 1)

        # 读取服务端 Prometheus 实时汇总
        metrics = client.get("/api/v1/metrics/summary").json()

    # ==================== 打印量化评测成绩单 ====================
    passed = sum(1 for _, ok, _ in checks if ok)
    print("=" * 72)
    print(f"📊 OpenGuard v0.2.0 全模态端到端量化评测报告  |  通过率: {passed}/{len(checks)} ({passed/len(checks)*100:.1f}%)")
    print("=" * 72)
    for name, ok, detail in checks:
        icon = "✅" if ok else "❌"
        print(f"  {icon} {name:<28} | {detail}")

    print("\n⏱️  [异步 Kafka + 独立 Worker 端到端耗时]")
    for k, v in async_latencies.items():
        print(f"  - {k:<44} : {v} ms")

    print("\n⚡ [100 请求 / 8 并发同步网关压测结果]")
    print(f"  - 实测吞吐 QPS           : {qps} req/s (总耗时 {bench_total_sec:.2f}s)")
    print(f"  - 冷请求耗时 (未命中缓存): P50={percentile(cold_latencies, 0.5)}ms | P95={percentile(cold_latencies, 0.95)}ms | P99={percentile(cold_latencies, 0.99)}ms (n={len(cold_latencies)})")
    print(f"  - 热请求耗时 (缓存命中)  : P50={percentile(warm_latencies, 0.5)}ms | P95={percentile(warm_latencies, 0.95)}ms | P99={percentile(warm_latencies, 0.99)}ms (n={len(warm_latencies)})")

    print("\n💰 [成本优化量化指标 (API 网关 Prometheus /metrics 同步链路统计)]")
    print(f"  - API 网关累计审核量     : {metrics['total_moderations']} 次")
    print(f"  - SHA-256 缓存命中率     : {metrics['cache_hit_ratio']*100:.1f}% ({metrics['cache_hits']} 次直出)")
    print(f"  - L2 大模型费用节省率    : {metrics['l2_saved_ratio']*100:.1f}% (CACHE + L0 短路结案)")
    if video_saving_pct is not None:
        print(f"  - 10s视频静态帧算力节省  : {video_saving_pct:.1f}% (相邻帧 dHash 去重)")
    print("=" * 72)

    if passed != len(checks):
        sys.exit(1)


if __name__ == "__main__":
    main()
