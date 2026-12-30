# Настройки hasher и прямой запуск Gear

## Переключение бранча hasher

Настройки находятся в `~/.hasher/`. Общий `config` задаёт `workdir`,
`target`, `packager` и активный APT-профиль через `apt_config`. Доступны
пары `apt.conf.sisyphus` / `sources.list.sisyphus`, `apt.conf.p10` /
`sources.list.p10`, `apt.conf.p11` / `sources.list.p11` и
`apt.conf.c10f2` / `sources.list.c10f2`. Обычные `apt.conf` и `sources.list`
относятся к Sisyphus. Файлы `apt.conf.<branch>` указывают на соответствующие
`sources.list.<branch>` с репозиториями и ключом подписи этого бранча.

Для сборки под p10 вызови `gearflow ml build --target p10`.
Для другого бранча подставь его имя. При прямом запуске hsh передавай
`--apt-config="$HOME/.hasher/apt.conf.p10"` и проверь источники вручную.
Сохраняй остальные настройки, существующие профили и общий `~/hasher`.
Если нужного профиля нет, подготовь его для целевого бранча с проверкой
подписи репозиториев и проверь перед использованием.

## Если Gearflow не поддерживает spec

Используй этот путь только при ограничении инструмента.
Блокировки из-за несохранённых правок, конфликтов, профиля или занятого
workdir сначала устрани. Соблюдай [общие правила сборки](build.md).

Из корня репозитория после проверки индекса возьми `HEAD`, если его
дерево точно совпадает с индексом. Иначе создай временный Git-объект
из индекса без изменения ветки. Проверь раскрытие имени и EVR у того же
снимка. Не включай в сборку правки вне индекса через `gear --commit`.

```bash
tree=$(git write-tree) || exit 1
snapshot=$(git rev-parse HEAD) || exit 1
if [ "$tree" != "$(git rev-parse 'HEAD^{tree}')" ]; then
    snapshot=$(git commit-tree "$tree" -p HEAD -m 'Local hasher build') || exit 1
fi
gear --tree-ish="$snapshot" --describe || exit 1
```

Подставь проверенные значения пакета, EVR, следующий свободный номер
лога и бранч для hsh. Сохрани значение `snapshot` между командами.

```bash
package=foo
logs_dir="$HOME/alt_work/logs/$package"
mkdir -p -- "$logs_dir" || exit 1
builder=hsh
branch=p10
repo=repo.$branch
if [ "$branch" = sisyphus ]; then repo=repo; fi
log="$logs_dir/0001-$package-1.0.0-alt1-$builder.log"
(
    set -o noclobber -o pipefail
    : >"$log" || exit 1
    gear --tree-ish="$snapshot" --hasher -- "$builder" --repo="$repo" --apt-config="$HOME/.hasher/apt.conf.$branch" \
        --no-sisyphus-check=gpg -v --mountpoints=/proc 2>&1 | tee -a "$log" >/dev/null
)
rc=$?
printf 'rc=%s log=%s\n' "$rc" "$log"
exit "$rc"
```

Дождись завершения. Отдельно прочитай `tail -n 120 "$log"`. Сверь код
выхода, итог hasher, включая `sisyphus_check`, и отсутствие неупакованных
файлов. При ошибке примени [общий порядок разбора](build.md#разбор-результата).
Для финализации без `run` используй [ручной способ](gitery.md).
