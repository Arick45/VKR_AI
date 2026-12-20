# Preseed-конфиг Debian 13 (trixie) для автоматической установки целевой ВМ.
# Шаблон: preseed/debian13.cfg.tpl; рендерит контроллер по запросу
# debian-installer'а:  GET /preseed/{vmid}.cfg
# Загрузка ВМ: -kernel/-initrd из /var/lib/vz/di + -append "auto=true url=..."

#### Локаль и клавиатура
d-i debian-installer/locale string en_US
d-i localechooser/supported-locales multiselect en_US.UTF-8
d-i keyboard-configuration/xkb-keymap select us

#### Сеть (статическая конфигурация от контроллера)
d-i netcfg/choose_interface select auto
d-i netcfg/disable_autoconfig boolean true
d-i netcfg/dhcp_failed note
d-i netcfg/dhcp_options select Configure network manually
d-i netcfg/get_ipaddress string __IP__
d-i netcfg/get_netmask string __NETMASK__
d-i netcfg/get_gateway string __GATEWAY__
d-i netcfg/get_nameservers string __DNS__
d-i netcfg/confirm_static boolean true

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

#### Разметка диска (весь диск, рецепт atomic)
d-i partman-auto/method string regular
d-i partman-auto/disk string /dev/sda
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

#### late_command: SSH-ключ контроллера, sudo, сигнал завершения установки
d-i preseed/late_command string mkdir -p /target/home/__USER__/.ssh; echo "__PUBKEY__" >> /target/home/__USER__/.ssh/authorized_keys; chroot /target chown -R __USER__:__USER__ /home/__USER__/.ssh; chmod 700 /target/home/__USER__/.ssh; chmod 600 /target/home/__USER__/.ssh/authorized_keys; echo "__USER__ ALL=(ALL) NOPASSWD:ALL" > /target/etc/sudoers.d/90-deploy; chmod 440 /target/etc/sudoers.d/90-deploy; sync; wget -q -O /dev/null __CTRLURL__/boot2disk/__VMID__; sync
