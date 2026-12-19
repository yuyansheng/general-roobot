$ErrorActionPreference = "Stop"
wsl -d Ubuntu-22.04 -- bash -lc "cd /mnt/d/project/general-roobot/runtime_data/third_party/astrbot_plugin_feiyu_voice/server && /root/.local/share/feiyu-voice/service-venv/bin/python -m feiyu_voice_service --config configs/voice_service.json"
