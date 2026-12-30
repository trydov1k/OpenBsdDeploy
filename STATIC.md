# Статические сайты на OpenBSD

[English](STATIC.en.md) · **Русский** · [Установка CLI](README.ru.md#установка)

Установите deploy.py по инструкции README. Для static достаточно Python 3.11+, существующего crontab root и httpd с обычным chroot /var/www. Каталог /var/www/htdocs/deploy должен принадлежать root и быть доступен для записи только администратору.

Профиль содержит name, repository, asset, kind (static), port и health. Для имени resume задайте корень httpd /htdocs/deploy/svc_resume/current/public. Используйте отдельный свободный порт на 127.0.0.1. Настройте MIME-типы из /usr/share/misc/mime.types. Проверьте конфигурацию httpd до установки.

Публикуйте стабильные релизы vX.Y.Z с tar.gz и соседним файлом .sha256. В корне архива нужен непустой index.html. Включайте только общедоступные файлы без ссылок и скрытых путей.

    doas deploy install resume.json
    doas deploy status resume
    doas deploy update resume
    doas deploy rollback resume
    doas deploy resume resume

При установке введите токен GitHub с правом Contents read для репозитория сайта. Обновления проверяются каждые пять минут. После отката они приостанавливаются до resume. При неудачной первой установке исправьте конфигурацию и повторите install. При ошибке обновления выполните doas deploy update resume --retry после исправления.

Сайт переключается через относительную ссылку current внутри chroot. Службой httpd управляет администратор. deploy не перезапускает её. Для внешнего доступа настройте обратный прокси с HTTPS на локальный порт сайта.
