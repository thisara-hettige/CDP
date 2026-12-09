#!/bin/bash
echo "Forcing NTP Time Sync..."
# We use sudo here, so it prompts you safely before GNU Radio starts
sudo timedatectl set-ntp true
sudo systemctl restart systemd-timesyncd

echo "Waiting 3 seconds for clock to settle..."
sleep 3

echo "Starting Chat Node..."
python3 chat_app.py
