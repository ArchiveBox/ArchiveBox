# Quickstart

<table role="presentation" class="app-banner"><tr><td>

<img src="https://archivebox.io/assets/icon.png" height="24" alt="" align="absmiddle"/>&nbsp; This guide covers the **self-hosted ArchiveBox server**.

</td></tr><tr><td>

See the [Quickstart](https://archivebox.io/#install) for setup options or get an ArchiveBox app.

[<img src="https://app.archivebox.io/docs/icons/apple.svg" height="18" alt="" align="absmiddle"/>&nbsp;macOS](https://app.archivebox.io/)
[<img src="https://app.archivebox.io/docs/icons/apple.svg" height="18" alt="" align="absmiddle"/>&nbsp;iOS](https://app.archivebox.io/)
[<img src="https://app.archivebox.io/docs/icons/android.svg" height="18" alt="" align="absmiddle"/>&nbsp;Android](https://android.archivebox.io/)
[<img src="https://app.archivebox.io/docs/icons/windows.svg" height="18" alt="" align="absmiddle"/>&nbsp;Windows](https://windows.archivebox.io/)
[<img src="https://app.archivebox.io/docs/icons/linux.svg" height="18" alt="" align="absmiddle"/>&nbsp;Linux](https://electron.archivebox.io/)
[<img src="https://archivebox.io/assets/install/browser-extension.png" height="18" alt="" align="absmiddle"/>&nbsp;Browser&nbsp;extension](https://extension.archivebox.io/)
[<img src="https://app.archivebox.io/docs/icons/docker.svg" height="18" alt="" align="absmiddle"/>&nbsp;Docker](https://archivebox.io/#install-compose)

</td></tr></table>

<div align="center">
<img src="https://imgur.zervice.io/ZbHpEf8.jpg" width="30%"/>
</div>

▶️ *It only takes about 5 minutes to get up and running with ArchiveBox.*

ArchiveBox [officially supports](https://github.com/ArchiveBox/ArchiveBox/wiki/Install#supported-systems) **macOS** and **Ubuntu** on `amd64` or `arm64`, [**Windows x64**](https://windows.archivebox.io/#get-started) via `ArchiveBox.exe`, and **Docker** on Linux and macOS.

For more detailed Docker and Docker Compose-specific instructions, see the [Docker](https://github.com/ArchiveBox/ArchiveBox/wiki/Docker) page.

---

## 1. Set up ArchiveBox

Follow the [README Instructions](https://github.com/ArchiveBox/ArchiveBox#quickstart) for your platform to get archivebox set up.

## 2. Get your list of URLs to archive

Follow the links here to find instructions for exporting a list of URLs from each service.

 - [Pinboard](https://pinboard.in/export/)
 - [Instapaper](https://instapaper.zendesk.com/hc/en-us/articles/30080578815245-Import-export-content-from-into-Instapaper)
 - [Reddit Saved Posts](https://github.com/csu/export-saved-reddit)
 - [Shaarli](https://www.mypersonnaldata.eu/shaarli/doc/Backup,-restore,-import-and-export.html#export-links-as)
 - [Unmark.it](http://help.unmark.it/import-export)
 - [Wallabag](https://doc.wallabag.org/en/user/import/wallabagv2.html)
 - [Chrome Bookmarks](https://support.google.com/chrome/answer/96816?hl=en)
 - [Firefox Bookmarks](https://support.mozilla.org/en-US/kb/export-firefox-bookmarks-to-backup-or-transfer)
 - [Safari Bookmarks](http://imgur.zervice.io/AtcvUZA.png)
 - [Opera Bookmarks](http://help.opera.com/Windows/12.10/en/importexport.html)
 - [Internet Explorer Bookmarks](https://support.microsoft.com/en-us/help/211089/how-to-import-and-export-the-internet-explorer-favorites-folder-to-a-32-bit-version-of-windows)
 - Chrome History: `bash ./bin/export_browser_history.sh --chrome`
 - Firefox History: `bash ./bin/export_browser_history.sh --firefox`
 - Safari History: `bash ./bin/export_browser_history.sh --safari`
 - Other File or URL: (e.g. RSS feed url, text file path) pass as second argument in the next step

 (If any of these links are broken, please submit an issue and I'll fix it)

## 3. Add your URLs to the archive

Pass in URLs directly, import a list of links from a file, or import from a feed URL. All via stdin:
```bash
archivebox add < your_urls.txt

# or if using plain Docker
docker run -v $PWD:/data -i archivebox/archivebox:dev add < your_urls.txt

# or if using Docker Compose
docker compose run --rm -T archivebox add < your_urls.txt

# any text containing URLs can ingested via stdin or as args
curl -fsSL 'https://getpocket.com/users/YOURUSERNAME/feed/all' | archivebox add
archivebox add 'https://example.com'
```

## ✅ Done!

Open `./archive` to view your archive data in the filesystem.

You can also use the interactive Web UI to view/manage/add links to your archive:
```bash
# with plain Docker:
docker run --ulimit nofile=8192:8192 -v $PWD:/data -it -p 5797:5797 archivebox/archivebox:dev

# with Docker Compose:
docker compose up -d

# or without Docker:
ulimit -Sn 8192  # Allow concurrent previews, SQLite connections, and capture hooks.
archivebox server

# Open /admin/ on the hostname or IP used to reach ArchiveBox.
# Local example: http://admin.archivebox.localhost:5797/admin/
# If BASE_URL is not configured yet, continue through the web setup wizard.
```

---

**Next Steps:**

```bash
archivebox help   # see info about all the available commands
```

 - Read [Usage](https://github.com/ArchiveBox/ArchiveBox/wiki/Usage) to learn about the various CLI and web UI functions
 - Read [Configuration](https://github.com/ArchiveBox/ArchiveBox/wiki/Configuration) to learn about the various archive method options
 - Read [Scheduled Archiving](https://github.com/ArchiveBox/ArchiveBox/wiki/Scheduled-Archiving) to learn how to set up automatic daily archiving
 - Read [Publishing Your Archive](https://github.com/ArchiveBox/ArchiveBox/wiki/Publishing-Your-Archive) if you want to host your archive for others to access online
 - Read [Troubleshooting](https://github.com/ArchiveBox/ArchiveBox/wiki/Troubleshooting) if you encounter any problems
