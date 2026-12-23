# Preseed-конфиг Debian 13 (trixie) для автоматической установки целевой ВМ.
# Шаблон: preseed/debian13.cfg.tpl; рендерит контроллер по запросу
# debian-installer'а:  GET /preseed/{vmid}.cfg
# Загрузка ВМ: -kernel/-initrd из /var/lib/vz/di + -append "auto=true url=..."

#### Локаль и клавиатура
d-i debian-installer/locale string en_US
d-i localechooser/supported-locales multiselect en_US.UTF-8
d-i keyboard-configuration/xkb-keymap select us

#### Сеть (блок зависит от net_mode: static/dhcp — вставляет контроллер)
d-i netcfg/choose_interface select auto
__NETCFG__

#### Имя хоста
d-i netcfg/get_hostname string __HOSTNAME__
d-i netcfg/get_domain string lab.local

#### Зеркало
d-i mirror/country string manual
d-i mirror/http/hostname string __MIRROR_HOST__
d-i mirror/http/directory string __MIRROR_DIR__
d-i mirror/http/proxy string

#### Часы
d-i clock-setup/utc boolean true
d-i time/zone string Europe/Moscow
d-i clock-setup/ntp boolean true

#### Учётные записи
d-i passwd/root-login boolean false
d-i passwd/user-fullname string Deploy
d-i passwd/username string __USER__
d-i passwd/user-password-crypted password __PASSHASH__

#### Разметка диска (весь ЗАГРУЗОЧНЫЙ диск; шина может быть scsi/sata -> /dev/sda
#### или virtio -> /dev/vda — подставляет контроллер по профилю ВМ)
d-i partman-auto/method string regular
d-i partman-auto/disk string __ROOTDISK__
d-i partman-auto/choose_recipe select atomic
d-i partman-partitioning/confirm_write_new_label boolean true
d-i partman/choose_partition select finish
d-i partman/confirm boolean true
d-i partman/confirm_nooverwrite boolean true

#### ПО
tasksel tasksel/first multiselect standard
d-i pkgsel/include string openssh-server sudo curl python3
popularity-contest popularity-contest/participate boolean false

#### GRUB
d-i grub-installer/only_debian boolean true
d-i grub-installer/bootdev string default

#### Финал
d-i finish-install/reboot_in_progress note
# По завершении установки ВМ ВЫКЛЮЧАЕТСЯ, а не перезагружается: иначе
# QEMU снова поднимает ядро установщика (args -kernel), и ВМ «зависает»
# в образе. Контроллер после сигнала boot2disk сам снимает args и
# запускает ВМ с диска (этап boot_from_disk).
d-i debian-installer/exit/poweroff boolean true

#### late_command: SSH-ключ контроллера, sudo, report-ip.service, сигнал
# report-ip.service (первая загрузка): сообщает контроллеру фактический
# адрес ВМ — в DHCP-режиме его принимает этап resolve_ip, в static —
# это контроль назначенного адреса.
d-i preseed/late_command string mkdir -p /target/home/__USER__/.ssh; echo "__PUBKEY__" >> /target/home/__USER__/.ssh/authorized_keys; chroot /target chown -R __USER__:__USER__ /home/__USER__/.ssh; chmod 700 /target/home/__USER__/.ssh; chmod 600 /target/home/__USER__/.ssh/authorized_keys; echo "__USER__ ALL=(ALL) NOPASSWD:ALL" > /target/etc/sudoers.d/90-deploy; chmod 440 /target/etc/sudoers.d/90-deploy; mkdir -p /target/usr/local/bin /target/etc/systemd/system/multi-user.target.wants; echo '#!/bin/sh' > /target/usr/local/bin/report-ip.sh; echo 'n=0' >> /target/usr/local/bin/report-ip.sh; echo 'while [ $n -lt 30 ]; do' >> /target/usr/local/bin/report-ip.sh; echo 'set -- $(hostname -I)' >> /target/usr/local/bin/report-ip.sh; echo 'if [ -n "$1" ]; then wget -q -O /dev/null __CTRLURL__/report-ip/__VMID__?ip=$1; exit 0; fi' >> /target/usr/local/bin/report-ip.sh; echo 'n=$((n+1))' >> /target/usr/local/bin/report-ip.sh; echo 'sleep 2' >> /target/usr/local/bin/report-ip.sh; echo 'done' >> /target/usr/local/bin/report-ip.sh; chmod 755 /target/usr/local/bin/report-ip.sh; echo '[Unit]' > /target/etc/systemd/system/report-ip.service; echo 'Description=Report VM ip to deploy controller' >> /target/etc/systemd/system/report-ip.service; echo 'After=network-online.target' >> /target/etc/systemd/system/report-ip.service; echo 'Wants=network-online.target' >> /target/etc/systemd/system/report-ip.service; echo '[Service]' >> /target/etc/systemd/system/report-ip.service; echo 'Type=oneshot' >> /target/etc/systemd/system/report-ip.service; echo 'ExecStart=/bin/sh /usr/local/bin/report-ip.sh' >> /target/etc/systemd/system/report-ip.service; echo '[Install]' >> /target/etc/systemd/system/report-ip.service; echo 'WantedBy=multi-user.target' >> /target/etc/systemd/system/report-ip.service; ln -sf /etc/systemd/system/report-ip.service /target/etc/systemd/system/multi-user.target.wants/report-ip.service; sync; wget -q -O /dev/null __CTRLURL__/boot2disk/__VMID__; sync
