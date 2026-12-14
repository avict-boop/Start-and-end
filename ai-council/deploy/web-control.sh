#!/usr/bin/env bash
# Управление «Советом нейросетей» из веб-интерфейса: обновление программы и перезапуск.
#
# Веб-интерфейс работает в контейнере и не имеет доступа к Docker и серверу (так безопаснее).
# Он только оставляет заявку — файл control/request («update» или «restart»). Служба systemd
# на сервере замечает заявку, выполняет её этим скриптом и записывает ход работы в control/,
# откуда веб-интерфейс показывает статус и журнал.
#
#   sudo bash deploy/web-control.sh install     — один раз: служба, права на config.yaml, branding/, control/
#   sudo bash deploy/web-control.sh update-now  — обновить сейчас из терминала (то же, что кнопка в вебе)
#   sudo bash deploy/web-control.sh rollback    — вернуть прошлую версию (то же, что кнопка «Вернуть прошлую версию»)
#
# Откуда обновляться: ветка stable — туда GitHub переносит версию, только когда прошли все тесты (.github/workflows/
# ai-council.yml). Нет такой ветки — из своей ветки, как раньше. Каждая установленная версия записывается в
# control/history — по ней «Вернуть прошлую версию».
#   bash deploy/web-control.sh run              — выполнить заявку (вызывает служба)
#   bash deploy/web-control.sh version          — записать сведения о версии
#   sudo bash deploy/web-control.sh backup-now  — резервная копия сейчас (сама делается каждую ночь)
#   sudo bash deploy/web-control.sh restore ФАЙЛ — восстановить из копии (backups/ai-council-….tgz)

set -Euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_DIR="$(git -C "$APP_DIR" rev-parse --show-toplevel 2>/dev/null || dirname "$APP_DIR")"
CONTROL="$APP_DIR/control"
APP_UID=1000   # пользователь внутри контейнера (см. Dockerfile)
UNIT=ai-council-control
LOG="$CONTROL/update.log"
BACKUPS="$APP_DIR/backups"     # резервные копии: ключи, настройки, логотип, архив заседаний, проекты
BACKUP_LOG="$CONTROL/backup.log"
GH_TOKEN_FILE="$CONTROL/github-token"   # ключ доступа к закрытому репозиторию (сохраняет сайт)
DEPLOY_DIR="$APP_DIR/.deploy"           # ключ сервера для GitHub (только чтение): закрытая часть — только у root
DEPLOY_KEY="$DEPLOY_DIR/id_ed25519"
REMOTE_JSON="$CONTROL/remote.json"      # есть ли новая проверенная версия — для сайта, когда репозиторий закрыт
CHECK_LOG="$CONTROL/check.log"
GIT_VIA=""                              # как удалось достучаться до GitHub: https, token или ssh
HISTORY="$CONTROL/history"     # установленные раньше версии: «коммит дата» по строке, последняя — предыдущая

compose() {
  local mode P=()
  mode="$(grep -E '^WEB_MODE=' "$APP_DIR/.env" 2>/dev/null | tail -n1 | cut -d= -f2 || true)"
  case "$mode" in https) P=(--profile https) ;; tunnel) P=(--profile web) ;; esac
  (cd "$APP_DIR" && docker compose "${P[@]}" "$@")
}

now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

drop_old_bot() {  # Telegram-бота в программе больше нет: контейнер, оставшийся от прошлой версии, убираем
  local ids
  ids="$(docker ps -aq --filter label=com.docker.compose.service=bot \
    --filter "label=com.docker.compose.project.working_dir=$APP_DIR" 2>/dev/null || true)"
  # shellcheck disable=SC2086
  if [[ -n "$ids" ]] && docker rm -f $ids >/dev/null 2>&1; then
    echo "== Остановлен Telegram-бот от прошлой версии: он больше не входит в программу"
  fi
  return 0
}

json_escape() { python3 -c 'import json,sys; print(json.dumps(sys.stdin.read().rstrip("\n")))' 2>/dev/null \
  || sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/^/"/' -e 's/$/"/' | tr -d '\n'; }

write_status() {  # write_status состояние действие сообщение
  mkdir -p "$CONTROL"
  local msg; msg="$(printf '%s' "$3" | json_escape)"
  printf '{"state": "%s", "action": "%s", "message": %s, "at": "%s"}\n' "$1" "$2" "$msg" "$(now)" >"$CONTROL/status.json.tmp"
  mv -f "$CONTROL/status.json.tmp" "$CONTROL/status.json"
  chmod 644 "$CONTROL/status.json" 2>/dev/null || true
}

github_token() {  # ключ доступа к закрытому репозиторию: с сайта («Настройки → Программа») или GITHUB_TOKEN в .env
  local t=""
  [[ -f "$GH_TOKEN_FILE" ]] && t="$(head -c 300 "$GH_TOKEN_FILE" 2>/dev/null | tr -d '[:space:]')"
  [[ -n "$t" ]] || t="$(env_get GITHUB_TOKEN | tr -d '[:space:]"'"'"'')"
  [[ "$t" =~ ^[A-Za-z0-9_]{20,255}$ ]] && printf '%s' "$t"  # только буквы, цифры и «_» — иначе не используем
  return 0
}

git_token() {  # git_token ключ команда… — по HTTPS с ключом доступа: он в заголовке (не в адресе и не в .git/config)
  local h; h="AUTHORIZATION: basic $(printf 'x-access-token:%s' "$1" | base64 | tr -d '\n')"; shift
  if [[ "$(printf '2.31\n%s\n' "$(git --version | awk '{print $3}')" | sort -V | head -n1)" == 2.31 ]]; then
    # git 2.31+: настройка через окружение — ключа не видно в списке процессов
    GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0="http.https://github.com/.extraheader" GIT_CONFIG_VALUE_0="$h" \
      GIT_TERMINAL_PROMPT=0 git -C "$REPO_DIR" "$@"
  else
    GIT_TERMINAL_PROMPT=0 git -c "http.https://github.com/.extraheader=$h" -C "$REPO_DIR" "$@"
  fi
}

github_known_hosts() {  # ключи GitHub (сверены с отпечатками на docs.github.com): чужой сервер не подставить
  local k f="$DEPLOY_DIR/known_hosts"
  : >"$f"
  for k in "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl" \
    "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBEmKSENjQEezOmxkZMy7opKgwFB9nkt5YRrYMjNuG5N87uRgg6CLrbo5wAdT/y6v0mKV0U2w0WZ2YB/++Tpockg=" \
    "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCj7ndNxQowgcQnjshcLrqPEiiphnt+VTTvDP6mHBL9j1aNUkY4Ue1gvwnGLVlOhGeYrnZaMgRK6+PKCUXaDbC7qtbW8gIkhL7aGCsOr/C56SJMy/BCZfxd1nWzAOxSDPgVsmerOBYfNqltV9/hWCqBywINIR+5dIg6JTJ72pcEpEjcYgXkE2YEFXV1JHnsKgbLWNlhScqb2UmyRkQyytRLtL+38TGxkxCflmO+5Z8CSSNY7GidjMIZ7Q4zMjA2n1nGrlTDkzwDCsw+wqFPGQA179cnfGWOWRVruj16z6XyvxvjJwbz0wQZ75XK5tKSb7FNyeIEs4TT4jk+S4dhPeAUC5y+bDYirYgM4GC7uEnztnZyaVWQ7B381AK4Qdrwt51ZqExKbQpTUNn+EjqoTwvqNj4kqx5QUCI0ThS/YkOxJCXmPUWZbhjpCg56i+2aB6CmK2JGhn57K5mj0MNdBXA4/WnwH6XoPWJzK5Nyu2zB3nAZp+S5hpQs+p1vN1/wsjk="; do
    printf 'github.com %s\n[ssh.github.com]:443 %s\n' "$k" "$k" >>"$f"
  done
}

ensure_deploy_key() {  # свой ключ сервера для GitHub: создаётся один раз; открытая часть — сайту (её можно показывать)
  if [[ ! -f "$DEPLOY_KEY" ]]; then
    command -v ssh-keygen >/dev/null 2>&1 || { echo "!! Нет ssh-keygen — ключ сервера для GitHub не создан"; return 1; }
    mkdir -p "$DEPLOY_DIR"; chmod 700 "$DEPLOY_DIR"
    ssh-keygen -q -t ed25519 -N "" -C "ai-council-server" -f "$DEPLOY_KEY" </dev/null || { echo "!! Не удалось создать ключ сервера"; return 1; }
    echo "== Создан ключ сервера для GitHub (только чтение): $(ssh-keygen -lf "$DEPLOY_KEY.pub" | awk '{print $2}')"
  fi
  chmod 700 "$DEPLOY_DIR"; chmod 600 "$DEPLOY_KEY"
  github_known_hosts
  mkdir -p "$CONTROL"
  cmp -s "$DEPLOY_KEY.pub" "$CONTROL/deploy-key.pub" || cp -f "$DEPLOY_KEY.pub" "$CONTROL/deploy-key.pub"
  chmod 644 "$CONTROL/deploy-key.pub" 2>/dev/null || true
}

git_ssh() {  # по SSH через порт 443 (ssh.github.com) с ключом сервера — так открывается и закрытый репозиторий
  [[ -f "$DEPLOY_KEY" && -f "$DEPLOY_DIR/known_hosts" ]] || return 128
  GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="ssh -i '$DEPLOY_KEY' -o IdentitiesOnly=yes -o BatchMode=yes \
-o StrictHostKeyChecking=yes -o UserKnownHostsFile='$DEPLOY_DIR/known_hosts' -o ConnectTimeout=20" \
    git -c "url.ssh://git@ssh.github.com:443/.insteadOf=https://github.com/" -C "$REPO_DIR" "$@"
}

git_remote() {  # git для обращений к GitHub: открыто или с ключом доступа, а не вышло — с ключом сервера по SSH
  local t rc=0; t="$(github_token)"
  if [[ -n "$t" ]]; then
    git_token "$t" "$@" 2>/dev/null && { GIT_VIA=token; return 0; } || rc=$?
  else
    GIT_TERMINAL_PROMPT=0 git -C "$REPO_DIR" "$@" 2>/dev/null && { GIT_VIA=https; return 0; } || rc=$?
  fi
  [[ $rc == 2 ]] && return 2                    # ls-remote --exit-code: GitHub ответил, такой ветки нет
  git_ssh "$@" 2>/dev/null && { GIT_VIA=ssh; return 0; } || return $?
}

update_source() {  # откуда обновляться: проверенная ветка stable, если она есть, иначе своя ветка
  local rc=0
  git_remote ls-remote --exit-code --heads origin stable >/dev/null 2>&1 || rc=$?
  if [[ $rc == 2 ]]; then  # GitHub ответил, ветки stable нет
    git -C "$REPO_DIR" rev-parse --abbrev-ref HEAD
  else  # есть — или GitHub недоступен (нет связи, закрыт без ключа): непроверенную ветку не подставляем
    echo stable
  fi
}

write_version() {
  mkdir -p "$CONTROL"
  local commit date subject branch remote label prev changes source
  commit="$(git -C "$REPO_DIR" rev-parse HEAD 2>/dev/null || echo unknown)"
  date="$(git -C "$REPO_DIR" log -1 --format=%cI 2>/dev/null || echo '')"
  subject="$(git -C "$REPO_DIR" log -1 --format=%s 2>/dev/null | json_escape)"
  branch="$(git -C "$REPO_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo '')"
  remote="$(git -C "$REPO_DIR" remote get-url origin 2>/dev/null || echo '')"
  source="${1:-$(update_source 2>/dev/null || echo "$branch")}"
  # номер версии: дата изменения и короткий код (2026.11.17 · 88047b7)
  label="$(git -C "$REPO_DIR" log -1 --format=%cd --date=format:%Y.%m.%d 2>/dev/null || echo '') · ${commit:0:7}"
  prev="$(tail -n1 "$HISTORY" 2>/dev/null | cut -d' ' -f1)"
  changes="[]"
  if [[ -n "$prev" && "$prev" != "$commit" ]]; then  # что изменилось с прошлой установленной версии
    changes="$(git -C "$REPO_DIR" log --format=%s "$prev..$commit" 2>/dev/null | head -n 30 \
      | python3 -c 'import json,sys; print(json.dumps([l.rstrip("\n")[:300] for l in sys.stdin if l.strip()], ensure_ascii=False))' \
      2>/dev/null || echo '[]')"
  fi
  printf '{"commit": "%s", "date": "%s", "subject": %s, "branch": "%s", "source": "%s", "remote": "%s", "label": "%s", "previous": "%s", "changes": %s, "written": "%s"}\n' \
    "$commit" "$date" "${subject:-\"\"}" "$branch" "$source" "$remote" "$label" "$prev" "$changes" "$(now)" >"$CONTROL/version.json"
  chmod 644 "$CONTROL/version.json" 2>/dev/null || true
}

rebuild() {
  fix_permissions
  ensure_swap
  echo "== Сборка образа (может занять несколько минут)"
  compose build -q || { echo "!! Ошибка сборки образа"; return 1; }
  echo "== Перезапуск"
  drop_old_bot
  compose up -d --force-recreate --remove-orphans || { echo "!! Ошибка перезапуска"; return 1; }
}

fix_permissions() {
  mkdir -p "$CONTROL" "$APP_DIR/branding"
  chown "$APP_UID" "$CONTROL" "$APP_DIR/config.yaml" 2>/dev/null || true
  chown -R "$APP_UID" "$APP_DIR/branding" 2>/dev/null || true
  chmod 755 "$CONTROL"; chmod 644 "$APP_DIR/config.yaml"
}

ensure_swap() {
  # На маленьком сервере (меньше 2 ГБ памяти) без подкачки вёрстка длинных отчётов и сборка образа могут
  # исчерпать память — тогда сервер «замирает» целиком. Файл подкачки на 2 ГБ превращает это в замедление.
  local mem swap free_mb
  mem="$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 0)"
  swap="$(awk '/SwapTotal/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 0)"
  ((mem > 0 && mem < 2000 && swap < 500)) || return 0
  [[ -e /swapfile ]] && return 0
  free_mb="$(df -Pm / | awk 'NR==2 {print $4}')"
  ((free_mb > 4000)) || { echo "!! Памяти ${mem} МБ и нет подкачки, но на диске мало места (${free_mb} МБ) — подкачку не создаю"; return 0; }
  echo "== Памяти ${mem} МБ и нет подкачки — включаю файл подкачки 2 ГБ (/swapfile)"
  if { fallocate -l 2G /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none; } \
      && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile; then
    grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
    sysctl -q vm.swappiness=10 2>/dev/null || true
    echo "== Подкачка включена"
  else
    rm -f /swapfile
    echo "!! Не удалось включить подкачку (на некоторых VPS это запрещено) — продолжаю без неё"
  fi
  return 0
}

do_update() {
  local branch cfg_backup before
  branch="$(update_source)"
  before="$(git -C "$REPO_DIR" rev-parse HEAD)"
  echo "== Обновление программы (из ветки $branch$([[ $branch == stable ]] && echo ': версии, прошедшие все тесты')) — $(now)"
  # Ваши настройки (config.yaml) — главнее версии из репозитория: убираем их на время обновления и возвращаем.
  cfg_backup="$(mktemp)"
  cp "$APP_DIR/config.yaml" "$cfg_backup"
  git -C "$REPO_DIR" checkout -q -- "$APP_DIR/config.yaml" 2>/dev/null || true
  # явная ссылка: клон мог быть одной ветки — тогда origin/stable сам не обновился бы
  if ! git_remote fetch -q origin "+refs/heads/$branch:refs/remotes/origin/$branch"; then
    cp "$cfg_backup" "$APP_DIR/config.yaml"; rm -f "$cfg_backup"
    if [[ -n "$(github_token)" ]]; then
      echo "!! Не удалось скачать обновление: нет связи с GitHub, или ключ доступа истёк либо не даёт доступа к репозиторию."
    elif [[ -f "$DEPLOY_KEY" ]]; then
      echo "!! Не удалось скачать обновление: нет связи с GitHub, или репозиторий закрыт, а ключ сервера не подключён к нему на GitHub (Settings → Deploy keys; «Настройки → Программа → Доступ к закрытому репозиторию»)."
    else
      echo "!! Не удалось скачать обновление: нет связи с GitHub, или репозиторий закрыт, а ключа нет («Настройки → Программа → Доступ к закрытому репозиторию»)."
    fi
    return 1
  fi
  if ! git -C "$REPO_DIR" merge -q --ff-only "origin/$branch"; then
    cp "$cfg_backup" "$APP_DIR/config.yaml"; rm -f "$cfg_backup"
    echo "!! Не удалось применить обновление: файлы программы на сервере меняли вручную."
    return 1
  fi
  cp "$cfg_backup" "$APP_DIR/config.yaml"; rm -f "$cfg_backup"
  if [[ "$(git -C "$REPO_DIR" rev-parse HEAD)" == "$before" ]]; then
    echo "== Уже стоит последняя проверенная версия — обновлять нечего"
    write_version "$branch"
    return 0
  fi
  # запомнить версию, с которой обновились, — к ней ведёт «Вернуть прошлую версию»
  [[ "$(tail -n1 "$HISTORY" 2>/dev/null | cut -d' ' -f1)" == "$before" ]] || { echo "$before $(now)" >>"$HISTORY"; chmod 644 "$HISTORY" 2>/dev/null || true; }
  echo "== Код обновлён до $(git -C "$REPO_DIR" log -1 --format='%h %s')"
  rebuild || return 1
  write_version "$branch"
  install_backup_timer
  echo "== Готово"
}

do_rollback() {  # вернуть версию, стоявшую до последнего обновления (настройки config.yaml сохраняются)
  local prev cur cfg_backup
  cur="$(git -C "$REPO_DIR" rev-parse HEAD)"
  prev="$(grep -v "^$cur " "$HISTORY" 2>/dev/null | tail -n1 | cut -d' ' -f1)"
  if [[ -z "$prev" ]]; then
    echo "!! Прошлая версия не записана — возвращать не к чему (запись ведётся с этого обновления)."
    return 1
  fi
  echo "== Возврат к прошлой версии $(git -C "$REPO_DIR" log -1 --format='%h %s' "$prev" 2>/dev/null || echo "$prev") — $(now)"
  cfg_backup="$(mktemp)"
  cp "$APP_DIR/config.yaml" "$cfg_backup"
  git -C "$REPO_DIR" checkout -q -- "$APP_DIR/config.yaml" 2>/dev/null || true
  if ! git -C "$REPO_DIR" reset -q --hard "$prev"; then
    cp "$cfg_backup" "$APP_DIR/config.yaml"; rm -f "$cfg_backup"
    echo "!! Не удалось вернуть прошлую версию"
    return 1
  fi
  cp "$cfg_backup" "$APP_DIR/config.yaml"; rm -f "$cfg_backup"
  # из истории убираем возвращённую версию: следующий возврат — ещё на шаг назад
  grep -v "^$prev " "$HISTORY" | grep -v "^$cur " >"$HISTORY.tmp" || true
  mv -f "$HISTORY.tmp" "$HISTORY"
  rebuild || return 1
  write_version
  echo "== Готово: стоит прошлая версия. «Обновить программу» снова поставит последнюю проверенную."
}

env_get() { grep -E "^$1=" "$APP_DIR/.env" 2>/dev/null | tail -n1 | cut -d= -f2- || true; }

do_backup() {
  # Копия всего, что нужно для восстановления на любом сервере: .env (ключи), config.yaml, branding/ и данные
  # программы (архив заседаний, отчёты, проекты закупки, копии страниц). Хранятся последние BACKUP_KEEP (14).
  local keep stamp tmp out remote free need vol
  keep="$(env_get BACKUP_KEEP)"; [[ "$keep" =~ ^[0-9]+$ ]] || keep=14
  stamp="$(date +%Y-%m-%d_%H%M)"
  out="$BACKUPS/ai-council-$stamp.tgz"
  echo "== Резервная копия — $(now)"
  mkdir -p "$BACKUPS"
  tmp="$(mktemp -d)"
  drop_old_bot
  if ! compose cp web:/app/runs "$tmp/runs" >/dev/null 2>&1; then
    # программа остановлена — данные берём прямо из тома Docker
    vol="$(docker volume ls -q | grep -E '(^|_)council-runs$' | head -n1)"
    if [[ -z "$vol" ]] || ! docker run --rm -v "$vol:/from:ro" -v "$tmp:/to" alpine sh -c 'cp -a /from /to/runs' >/dev/null 2>&1; then
      echo "!! Не удалось скопировать данные программы"; rm -rf "$tmp"; return 1
    fi
  fi
  cp "$APP_DIR/.env" "$APP_DIR/config.yaml" "$tmp/" 2>/dev/null || true
  if [[ -d "$APP_DIR/branding" ]]; then cp -r "$APP_DIR/branding" "$tmp/branding"; fi
  if [[ -d "$DEPLOY_DIR" ]]; then cp -a "$DEPLOY_DIR" "$tmp/.deploy"; fi   # ключ сервера для GitHub — тоже
  need="$(du -sm "$tmp" | cut -f1)"; free="$(df -Pm "$BACKUPS" | awk 'NR==2 {print $4}')"
  if ((free < need + 500)); then
    echo "!! Мало места на диске (свободно ${free} МБ, нужно ~${need} МБ) — копия не сделана"; rm -rf "$tmp"; return 1
  fi
  if ! tar czf "$out.part" -C "$tmp" .; then
    echo "!! Не удалось упаковать копию"; rm -rf "$tmp" "$out.part"; return 1
  fi
  mv -f "$out.part" "$out"; rm -rf "$tmp"
  # в копии ключи: файлы читает только владелец (сайт в контейнере — пользователь 1000 — отдаёт их на скачивание)
  chown -R "$APP_UID" "$BACKUPS"; chmod 700 "$BACKUPS"; chmod 600 "$BACKUPS"/ai-council-*.tgz
  ls -1t "$BACKUPS"/ai-council-*.tgz 2>/dev/null | tail -n +$((keep + 1)) | xargs -r rm -f
  # по желанию — копия вне сервера (rclone: Google Drive, Яндекс Диск, S3…; BACKUP_RCLONE=имя:папка в .env)
  remote="$(env_get BACKUP_RCLONE)"
  if [[ -n "$remote" ]]; then
    if command -v rclone >/dev/null 2>&1 && rclone copy "$out" "$remote" >/dev/null 2>&1; then
      echo "== Копия отправлена в $remote"
    else
      echo "!! Копия не отправлена в $remote (нет rclone или он не настроен) — на сервере она есть"
    fi
  fi
  echo "== Готово: $(basename "$out"), $(du -h "$out" | cut -f1); хранятся последние $keep"
}

do_restore() {  # do_restore ФАЙЛ — восстановление поверх текущих данных
  local file="$1" tmp
  [[ -f "$file" ]] || { echo "!! Нет файла $file"; return 1; }
  echo "== Восстановление из $(basename "$file") — $(now)"
  tmp="$(mktemp -d)"
  tar xzf "$file" -C "$tmp" || { echo "!! Не удалось распаковать копию"; rm -rf "$tmp"; return 1; }
  if [[ -f "$tmp/.env" ]]; then cp "$tmp/.env" "$APP_DIR/.env"; chmod 600 "$APP_DIR/.env"; fi
  if [[ -f "$tmp/config.yaml" ]]; then cp "$tmp/config.yaml" "$APP_DIR/config.yaml"; fi
  if [[ -d "$tmp/branding" ]]; then mkdir -p "$APP_DIR/branding"; cp -r "$tmp/branding/." "$APP_DIR/branding/"; fi
  if [[ -f "$tmp/.deploy/id_ed25519" ]]; then
    mkdir -p "$DEPLOY_DIR"; cp -a "$tmp/.deploy/." "$DEPLOY_DIR/"; chmod 700 "$DEPLOY_DIR"; chmod 600 "$DEPLOY_KEY"
  fi
  fix_permissions
  compose up -d web >/dev/null
  if [[ -d "$tmp/runs" ]]; then
    compose cp "$tmp/runs/." web:/app/runs || { echo "!! Не удалось вернуть данные программы"; rm -rf "$tmp"; return 1; }
  fi
  rm -rf "$tmp"
  compose up -d --force-recreate --remove-orphans >/dev/null   # при запуске программа вернёт себе права на данные
  echo "== Готово: данные восстановлены, программа перезапущена"
}

install_backup_timer() {  # ночная резервная копия (systemd); повторный вызов ничего не ломает
  if ! command -v systemctl >/dev/null 2>&1 || [[ ! -d /run/systemd/system ]]; then return 0; fi
  printf '%s\n' "[Unit]" "Description=AI Council: резервная копия (ключи, настройки, архив заседаний)" "" \
    "[Service]" "Type=oneshot" "ExecStart=/usr/bin/env bash $APP_DIR/deploy/web-control.sh backup-now" \
    >/etc/systemd/system/ai-council-backup.service
  printf '%s\n' "[Unit]" "Description=AI Council: резервная копия каждую ночь" "" \
    "[Timer]" "OnCalendar=*-*-* 03:30:00" "RandomizedDelaySec=20min" "Persistent=true" "" \
    "[Install]" "WantedBy=timers.target" >/etc/systemd/system/ai-council-backup.timer
  systemctl daemon-reload
  if systemctl enable --now ai-council-backup.timer >/dev/null 2>&1; then
    echo "== Ночные резервные копии включены (папка $BACKUPS)"
  fi
  return 0
}

do_restart() {
  echo "== Перезапуск — $(now)"
  drop_old_bot
  compose up -d --force-recreate --remove-orphans && echo "== Готово"
}

do_check() {  # есть ли новая проверенная версия — для сайта, когда GitHub не пускает его самого (репозиторий закрыт)
  local branch head behind commits ok=true err="" sha=""
  ensure_deploy_key || true
  head="$(git -C "$REPO_DIR" rev-parse HEAD 2>/dev/null || echo unknown)"
  branch="$(update_source)"
  if git_remote fetch -q origin "+refs/heads/$branch:refs/remotes/origin/$branch"; then
    sha="$(git -C "$REPO_DIR" rev-parse "origin/$branch")"
    behind="$(git -C "$REPO_DIR" rev-list --count "HEAD..origin/$branch" 2>/dev/null || echo 0)"
    commits="$(git -C "$REPO_DIR" log --format='%h%x09%cI%x09%s' "HEAD..origin/$branch" 2>/dev/null | head -n 30 \
      | python3 -c 'import json,sys; print(json.dumps([dict(zip(("sha","date","title"),l.rstrip("\n").split("\t",2))) for l in sys.stdin if l.strip()], ensure_ascii=False))' \
      2>/dev/null || echo '[]')"
    echo "== Проверка обновлений ($GIT_VIA): новых версий — $behind"
  else
    ok=false; behind=0; commits="[]"
    if [[ -f "$DEPLOY_KEY" ]]; then
      err="GitHub не пускает сервер: если репозиторий закрыт, ключ сервера ещё не подключён к нему (Deploy keys)"
    else
      err="нет связи с GitHub"
    fi
    echo "!! Проверка обновлений: $err"
  fi
  printf '{"ok": %s, "head": "%s", "branch": "%s", "commit": "%s", "behind": %s, "commits": %s, "via": "%s", "error": "%s", "checked_at": %s}\n' \
    "$ok" "$head" "$branch" "$sha" "${behind:-0}" "$commits" "$GIT_VIA" "$err" "$(date +%s)" >"$REMOTE_JSON.tmp"
  mv -f "$REMOTE_JSON.tmp" "$REMOTE_JSON"; chmod 644 "$REMOTE_JSON" 2>/dev/null || true
  $ok
}

cmd_check() {  # проверка — тихая: свой журнал, статус кнопок сайта не трогает
  mkdir -p "$CONTROL"
  local rc=0
  do_check >>"$CHECK_LOG" 2>&1 || rc=$?
  tail -n 100 "$CHECK_LOG" >"$CHECK_LOG.tmp" 2>/dev/null && mv -f "$CHECK_LOG.tmp" "$CHECK_LOG"
  chmod 644 "$CHECK_LOG" 2>/dev/null || true
  return "$rc"
}

run_action() {  # run_action update|restart  (вывод — в журнал)
  local action="$1" rc=0
  write_status running "$action" "выполняется"
  : >"$LOG"; chmod 644 "$LOG" 2>/dev/null || true
  case "$action" in
    update)  do_update >>"$LOG" 2>&1 || rc=$? ;;
    restart) do_restart >>"$LOG" 2>&1 || rc=$? ;;
    rollback) do_rollback >>"$LOG" 2>&1 || rc=$? ;;
    backup)  do_backup >>"$LOG" 2>&1 || rc=$? ;;
    *) echo "неизвестная заявка: $action" >>"$LOG"; rc=2 ;;
  esac
  if ((rc == 0)); then
    write_status "done" "$action" "$(tail -n1 "$LOG")"
  else
    write_status failed "$action" "$(grep -E '^!!' "$LOG" | tail -n1 || tail -n1 "$LOG")"
  fi
  return "$rc"
}

cmd_run() {
  install_backup_timer >/dev/null 2>&1 || true   # после обновления — ночные копии включаются при первой заявке
  [[ -f "$CONTROL/request" ]] || exit 0
  local action
  action="$(tr -cd 'a-z\n' <"$CONTROL/request" | head -n1)"
  rm -f "$CONTROL/request"
  if [[ "$action" == check ]]; then cmd_check; return 0; fi
  run_action "${action:-update}"
  local rc=$?
  cmd_check >/dev/null 2>&1 || true   # после обновления или перезапуска — свежие сведения о версиях для сайта
  return "$rc"
}

cmd_install() {
  [[ $EUID -eq 0 ]] || { echo "Запустите с sudo: sudo bash $0 install" >&2; exit 1; }
  fix_permissions
  write_version
  [[ -f "$CONTROL/status.json" ]] || write_status idle "" ""
  if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
    cat >/etc/systemd/system/$UNIT.service <<EOF
[Unit]
Description=AI Council: заявки из веб-интерфейса (обновление, перезапуск)

[Service]
Type=oneshot
ExecStart=/usr/bin/env bash $APP_DIR/deploy/web-control.sh run
EOF
    cat >/etc/systemd/system/$UNIT.path <<EOF
[Unit]
Description=AI Council: следить за заявками из веб-интерфейса

[Path]
PathExists=$CONTROL/request
Unit=$UNIT.service

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable --now "$UNIT.path" >/dev/null
    echo "✓ Служба $UNIT включена: обновлять и перезапускать программу можно из веб-интерфейса (Настройки → Программа)."
  else
    echo "! systemd не найден: настройки из веба работают, а обновление — только командой: sudo bash $0 update-now" >&2
  fi
  install_backup_timer
  cmd_check >/dev/null 2>&1 || true   # ключ сервера для GitHub и сведения о новых версиях
  # помощник ai-council update тоже обновляет с сохранением ваших настроек
  local helper=/usr/local/bin/ai-council
  if [[ -f "$helper" ]] && ! grep -q 'web-control.sh update-now' "$helper"; then
    sed -i "s|^  update) .*|  update)  bash \"$APP_DIR/deploy/web-control.sh\" update-now ;;|" "$helper"
  fi
  # пересоздать контейнеры, чтобы веб получил доступ на запись к настройкам
  drop_old_bot
  compose up -d --remove-orphans >/dev/null 2>&1 || true
}

cmd_backup_now() {  # ночная копия (таймер) и из терминала: свой журнал, статус кнопок сайта не трогает
  mkdir -p "$CONTROL"
  local rc=0
  cmd_check >/dev/null 2>&1 || true   # заодно — раз в сутки свежие сведения о новых версиях
  do_backup >>"$BACKUP_LOG" 2>&1 || rc=$?
  tail -n 200 "$BACKUP_LOG" >"$BACKUP_LOG.tmp" 2>/dev/null && mv -f "$BACKUP_LOG.tmp" "$BACKUP_LOG"
  chmod 644 "$BACKUP_LOG" 2>/dev/null || true
  tail -n 2 "$BACKUP_LOG"
  return "$rc"
}

cmd_update_now() {
  if run_action update; then tail -n 3 "$LOG"; echo "Обновлено."; else cat "$LOG"; exit 1; fi
}

case "${1:-}" in
  install)    cmd_install ;;
  run)        cmd_run ;;
  update-now) cmd_update_now ;;
  rollback)   if run_action rollback; then tail -n 3 "$LOG"; else cat "$LOG"; exit 1; fi ;;
  version)    write_version ;;
  backup-now) cmd_backup_now ;;
  check)      cmd_check; cat "$REMOTE_JSON" 2>/dev/null ;;
  restore)    [[ -n "${2:-}" ]] || { echo "Укажите файл: restore backups/ai-council-ДАТА.tgz" >&2; exit 2; }
              do_restore "$2" ;;
  *) sed -n '2,15p' "$0"; exit 2 ;;
esac
