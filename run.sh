#!/bin/bash
# Claude Monitor — mobile-optimized live dashboard
cd "$(dirname "$0")"
source venv/bin/activate

# 设置访问密码（修改为你自己的密码）
export MONITOR_PASSWORD="${MONITOR_PASSWORD:-claude2026}"

exec python app.py
