#!/bin/sh
# late_command: SSH-ключ контроллера, sudo, report-ip.service, сигнал
# Выполняется установщиком в конце установки (в chroot /target).
# Placeholders __USER__, __PUBKEY__, __CTRLURL__, __VMID__
# подставляются preseed_server.py перед отдачей preseed-файла.

set -e

# --- 1. SSH-ключ контроллера ---
mkdir -p /target/home/__USER__/.ssh
echo "__PUBKEY__" >> /target/home/__USER__/.ssh/authorized_keys
chroot /target chown -R __USER__:__USER__ /home/__USER__/.ssh
chmod 700 /target/home/__USER__/.ssh
chmod 600 /target/home/__USER__/.ssh/authorized_keys

# --- 2. sudo без пароля для пользователя деплоя ---
echo "__USER__ ALL=(ALL) NOPASSWD:ALL" > /target/etc/sudoers.d/90-deploy
chmod 440 /target/etc/sudoers.d/90-deploy

# --- 3. report-ip.sh: сообщает контроллеру фактический IP ВМ ---
mkdir -p /target/usr/local/bin /target/etc/systemd/system/multi-user.target.wants

cat > /target/usr/local/bin/report-ip.sh <<'EOF'
#!/bin/sh
n=0
while [ $n -lt 30 ]; do
    set -- $(hostname -I)
    if [ -n "$1" ]; then
        wget -q -O /dev/null __CTRLURL__/report-ip/__VMID__?ip=$1
        exit 0
    fi
    n=$((n+1))
    sleep 2
done
EOF

chmod 755 /target/usr/local/bin/report-ip.sh

# --- 4. systemd-юнит report-ip.service ---
cat > /target/etc/systemd/system/report-ip.service <<'EOF'
[Unit]
Description=Report VM ip to deploy controller
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/sh /usr/local/bin/report-ip.sh

[Install]
WantedBy=multi-user.target
EOF

ln -sf /etc/systemd/system/report-ip.service \
       /target/etc/systemd/system/multi-user.target.wants/report-ip.service

# --- 5. Синхронизация и сигнал контроллеру о завершении установки ---
sync
wget -q -O /dev/null __CTRLURL__/boot2disk/__VMID__
sync
