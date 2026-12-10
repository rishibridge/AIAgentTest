#!/usr/bin/env python3
"""
GCP Cloud Run Usage & Funnel Telemetry Report for PRISM / Ally.
Run: python ally/scripts/gcp_usage_report.py --days 30
"""
import argparse
import json
import shutil
import subprocess
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse


BOT_MARKERS = (
    "bot", "crawler", "spider", "slurp", "preview", "whatsapp", "facebookexternalhit",
    "linkedinbot", "twitterbot", "slackbot", "discordbot", "telegrambot", "curl",
    "python", "go-http", "oai-searchbot", "gptbot", "duckduckbot", "applebot",
)


def run_gcloud_logging(query: str, limit: int, days: int):
    gcloud_bin = shutil.which("gcloud") or shutil.which("gcloud.cmd") or "gcloud"
    cmd = [
        gcloud_bin, "logging", "read", query,
        f"--limit={limit}",
        f"--freshness={days}d",
        "--format=json",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    raw = (res.stdout or "").strip()
    return json.loads(raw) if raw else []


def is_bot(ua: str) -> bool:
    low = (ua or "").lower()
    return (not low) or any(m in low for m in BOT_MARKERS)


def main():
    parser = argparse.ArgumentParser(description="Summarize PRISM / Ally GCP Cloud Run traffic & funnel telemetry.")
    parser.add_argument("--service", default="prism-platform")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--limit", type=int, default=2000)
    args = parser.parse_args()

    req_query = f'resource.type="cloud_run_revision" AND resource.labels.service_name="{args.service}" AND logName:"run.googleapis.com%2Frequests"'
    tel_query = f'resource.type="cloud_run_revision" AND resource.labels.service_name="{args.service}" AND jsonPayload.log_type="ally_funnel_telemetry"'

    print(f"\nFetching last {args.days} day(s) of logs for Cloud Run service '{args.service}'...")
    reqs = run_gcloud_logging(req_query, args.limit, args.days)
    tels = run_gcloud_logging(tel_query, args.limit, args.days)

    reqs.sort(key=lambda e: e.get("timestamp", ""))
    tels.sort(key=lambda e: e.get("timestamp", ""))

    human_ips = set()
    bot_reqs = 0
    cold_starts = 0
    errors = 0
    api_counts = Counter()

    for e in reqs:
        h = e.get("httpRequest", {})
        ua = h.get("userAgent", "")
        st = int(h.get("status", 0) or 0)
        path = urlparse(h.get("requestUrl", "")).path
        lat_s = float(str(h.get("latency", "0s")).rstrip("s") or 0)
        if st >= 400:
            errors += 1
        if path == "/" and lat_s >= 3.0:
            cold_starts += 1
        if is_bot(ua):
            bot_reqs += 1
        else:
            human_ips.add(h.get("remoteIp", "unknown"))
        if path.startswith("/api/"):
            api_counts[(h.get("requestMethod", ""), path)] += 1

    print("\n=== HTTP TRAFFIC SUMMARY ===")
    print(f"  Total requests:    {len(reqs)} (bot/crawler: {bot_reqs}, 4xx/5xx errors: {errors})")
    print(f"  Unique human IPs:  {len(human_ips)}")
    print(f"  Cold starts (>=3s): {cold_starts}")
    if api_counts:
        print("\n  Top API Endpoints:")
        for (m, p), cnt in api_counts.most_common(15):
            print(f"    {cnt:4d}  {m:6s} {p}")

    print("\n=== FUNNEL TELEMETRY SUMMARY ===")
    if not tels:
        print("  No funnel telemetry events recorded in this window yet.")
    else:
        ev_counts = Counter()
        sessions_by_ev = defaultdict(set)
        for t in tels:
            jp = t.get("jsonPayload", {})
            ev = jp.get("event", "unknown")
            sid = jp.get("session_id", "anon")
            ev_counts[ev] += 1
            sessions_by_ev[ev].add(sid)
        funnel_order = [
            "gate_viewed", "terms_accepted", "landing_viewed",
            "hook_started", "hook_completed", "demo_started", "demo_phase_viewed",
            "patient_picker_opened", "new_user_modal_opened",
            "live_chat_opened", "clinician_opened", "feedback_modal_opened",
        ]
        seen = set()
        for ev in funnel_order:
            if ev in ev_counts:
                print(f"  {ev:24s}  events={ev_counts[ev]:4d}  unique_sessions={len(sessions_by_ev[ev]):4d}")
                seen.add(ev)
        for ev, cnt in ev_counts.most_common():
            if ev not in seen:
                print(f"  {ev:24s}  events={cnt:4d}  unique_sessions={len(sessions_by_ev[ev]):4d}")


if __name__ == "__main__":
    main()
