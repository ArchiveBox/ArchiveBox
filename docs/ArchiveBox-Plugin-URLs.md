# ArchiveBox plugin URLs

Use a snapshot detail URL for `{detail}` and its authorized file root for `{files}`. Substitute the saved filename and the ArchiveResult ID from that snapshot. Percent-encode each path segment and each query value once. The examples show compatible options together. Alternative layouts, selections and renderers are mutually exclusive.

## Viewers (9)

These examples open the first page of a filtered queryset. Replace the folder and tag IDs, domain, query and column number with values from the collection. Graph links use the 32-character hexadecimal snapshot ID without dashes.

- List `/admin/core/snapshot/?viewer=list&folder={folder}&tag={tag}&domain=archivebox.io&q=archivebox&o=-1&p=1`
- Grid `/admin/core/snapshot/?viewer=grid&folder={folder}&tag={tag}&domain=archivebox.io&q=archivebox&o=-1&p=1`
- Articles `/admin/core/snapshot/?viewer=articlegrid&folder={folder}&tag={tag}&domain=archivebox.io&q=filetype%3Aarticle&o=-1&p=1`
- Graph `/admin/core/snapshot/?viewer=graph&folder={folder}&tag={tag}&domain=archivebox.io&q=archivebox&o=-1&p=1#collection/snapshot/{snapshot_id}?hops=2&all=1&dir=out&host=archivebox.io&redirect=1&status=archived&offset=1&map=1&x=0&y=0`
- Music `/admin/core/snapshot/?viewer=musiclist&folder={folder}&tag={tag}&domain=archivebox.io&q=filetype%3Amusic&o=-1&p=1`
- PDFs `/admin/core/snapshot/?viewer=pdfgrid&folder={folder}&tag={tag}&domain=archivebox.io&q=filetype%3Apaper&o=-1&p=1`
- Podcasts `/admin/core/snapshot/?viewer=podcastlist&folder={folder}&tag={tag}&domain=archivebox.io&q=filetype%3Apodcast&o=-1&p=1`
- Discussions `/admin/core/snapshot/?viewer=discussions&folder={folder}&tag={tag}&domain=news.ycombinator.com&q=domain%3Anews.ycombinator.com&o=-1&p=1`
- Video Grid `/admin/core/snapshot/?viewer=vidgrid&folder={folder}&tag={tag}&domain=archivebox.io&q=filetype%3Avideo&o=-1&p=1`

## Previewers (9)

The file browser opens at the root of the snapshot. Repeat `browse_path` for additional files. The filter affects the visible list. The renderer receives only its own `previewer_*` options.

- Article `{detail}?header=collapsed#?files=1&browse_mode=split&browse_path=readability%2Fcontent.html&browse_filter=html&browse_sort=-size,name&browse_focus=readability%2Fcontent.html&previewer=article`
- Audio `{detail}?header=collapsed#?files=1&browse_mode=split&browse_path=ytdlp%2F{track}.ogg&browse_filter=ogg&browse_sort=-size,name&browse_focus=ytdlp%2F{track}.ogg&previewer=audio`
- Citations `{detail}?header=collapsed#?files=1&browse_mode=split&browse_path=citationgraph%2Fscholarly-article.jsonld&browse_filter=json&browse_sort=-size,name&browse_focus=citationgraph%2Fscholarly-article.jsonld&previewer=citations&previewer_paper=0&previewer_filter=Daher`
- Image `{detail}?header=collapsed#?files=1&browse_mode=split&browse_path=screenshot%2Fscreenshot.png&browse_filter=png&browse_sort=-size,name&browse_focus=screenshot%2Fscreenshot.png&previewer=image`
- JSON-LD `{detail}?header=collapsed#?files=1&browse_selection=jsonld&browse_mode=split&browse_path=jsonld%2F&browse_filter=graph&browse_sort=-size,name&browse_focus=jsonld%2Fgraph.jsonld&previewer=jsonld`
- CAD model `{detail}?header=collapsed#?files=1&browse_mode=split&browse_path=caddl%2Ffiles%2FNeilArmstrong.glb&browse_filter=glb&browse_sort=-size,name&browse_focus=caddl%2Ffiles%2FNeilArmstrong.glb&previewer=model`
- PDF `{detail}?header=collapsed#?files=1&browse_mode=split&browse_path=pdf%2Foutput.pdf&browse_filter=pdf&browse_sort=-size,name&browse_focus=pdf%2Foutput.pdf&previewer=pdf`
- Source `{detail}?header=collapsed#?files=1&browse_mode=split&browse_path=readability%2Fcontent.html&browse_path=defuddle%2F&browse_filter=html&browse_sort=-size,name&browse_focus=readability%2Fcontent.html&previewer=source&previewer_highlight=0&previewer_lineno=96`
- Video `{detail}?header=collapsed#?files=1&browse_mode=split&browse_path=ytdlp%2F{track}.webm&browse_filter=webm&browse_sort=-size,name&browse_focus=ytdlp%2F{track}.webm&previewer=video`

## File browser

- JSON-LD files `{files}/?files=1&browse_selection=jsonld`
- Named selection and grid grouping `{detail}?header=collapsed#?files=1&browse_mode=grid&browse_selection=gallery&browse_path=screenshot%2F&browse_filter=screenshot&browse_sort=-size,name&browse_type=Images&browse_focus=screenshot%2Fscreenshot.png`
- Standalone directory `{files}/readability/?files=1&browse_mode=preview&browse_filter=content&browse_sort=name&browse_focus=content.html&previewer=source&previewer_highlight=0&previewer_lineno=96`
- ZIP repository `{files}/git/repository.zip?preview=1&raw=1&browse_zip=repository-tree&browse_mode=split&browse_filter=README&browse_sort=name&browse_focus=README.md&previewer=article`

## Full cards (99)

These links target the primary output of each full card. A full card can open the file browser itself. Use the saved path from the result when its primary filename varies. Use `titlebar=1` for the full header. A selected media track can also start at `card_time` seconds.

- accessibility `{detail}?header=collapsed#accessibility/accessibility.json?preview=1&titlebar=1`
- archiveimport `{detail}?header=collapsed#archiveimport/metadata.json?preview=1&titlebar=1`
- archivewebpage `{detail}?header=collapsed#archivewebpage/archivewebpage.wacz?preview=1&titlebar=1`
- bilibili `{detail}?header=collapsed#bilibili/social-media-posting.jsonld?preview=1&card=bilibili&titlebar=1`
- bluesky `{detail}?header=collapsed#bluesky/social-media-posting.jsonld?preview=1&card=bluesky&titlebar=1`
- box `{detail}?header=collapsed#box/downloads.json?preview=1&titlebar=1`
- caddl `{detail}?header=collapsed#caddl/downloads.json?preview=1&titlebar=1`
- calendar `{detail}?header=collapsed#calendar/downloads.json?preview=1&titlebar=1`
- canva `{detail}?header=collapsed#canva/downloads.json?preview=1&titlebar=1`
- chrome `{detail}?header=collapsed#chrome/navigation.json?preview=1&titlebar=1`
- chrome_mhtml `{detail}?header=collapsed#chrome_mhtml/snapshot.mhtml?preview=1&titlebar=1`
- claudechrome `{detail}?header=collapsed#claudechrome/conversation.json?preview=1&titlebar=1`
- claudecode `{detail}?header=collapsed#claudecode/{output}?preview=1&titlebar=1`
- claudecodecleanup `{detail}?header=collapsed#claudecodecleanup/cleanup_report.txt?preview=1&titlebar=1`
- claudecodeextract `{detail}?header=collapsed#claudecodeextract/response.txt?preview=1&titlebar=1`
- comments `{detail}?header=collapsed#comments/social-media-posting.jsonld?preview=1&card=comments&titlebar=1`
- consolelog `{detail}?header=collapsed#consolelog/console.jsonl?preview=1&titlebar=1`
- discord `{detail}?header=collapsed#discord/social-media-posting.jsonld?preview=1&card=discord&titlebar=1`
- dns `{detail}?header=collapsed#dns/dns.jsonl?preview=1&titlebar=1`
- drawio `{detail}?header=collapsed#drawio/downloads.json?preview=1&titlebar=1`
- dropbox `{detail}?header=collapsed#dropbox/downloads.json?preview=1&titlebar=1`
- email `{detail}?header=collapsed#email/email.json?preview=1&titlebar=1`
- excalidraw `{detail}?header=collapsed#excalidraw/downloads.json?preview=1&titlebar=1`
- facebook `{detail}?header=collapsed#facebook/social-media-posting.jsonld?preview=1&card=facebook&titlebar=1`
- figma `{detail}?header=collapsed#figma/downloads.json?preview=1&titlebar=1`
- forumdl `{detail}?header=collapsed#forumdl/forum.jsonl?preview=1&titlebar=1`
- gallerydl `{detail}?header=collapsed#gallerydl/info.json?preview=1&titlebar=1`
- git `{detail}?header=collapsed#git/repository.zip?preview=1&titlebar=1`
- gitea `{detail}?header=collapsed#gitea/discussion-forum-posting.jsonld?preview=1&card=gitea&titlebar=1`
- github `{detail}?header=collapsed#github/discussion-forum-posting.jsonld?preview=1&card=github&titlebar=1`
- gitlab `{detail}?header=collapsed#gitlab/discussion-forum-posting.jsonld?preview=1&card=gitlab&titlebar=1`
- googledocs `{detail}?header=collapsed#googledocs/exports.json?preview=1&titlebar=1`
- googledrive `{detail}?header=collapsed#googledrive/downloads.json?preview=1&titlebar=1`
- hashes `{detail}?header=collapsed#hashes/hashes.json?preview=1&titlebar=1`
- headers `{detail}?header=collapsed#headers/headers.json?preview=1&titlebar=1`
- htmltotext `{detail}?header=collapsed#htmltotext/htmltotext.txt?preview=1&titlebar=1`
- huggingface `{detail}?header=collapsed#huggingface/software-source-code.jsonld?preview=1&card=huggingface&titlebar=1`
- iclouddrive `{detail}?header=collapsed#iclouddrive/downloads.json?preview=1&titlebar=1`
- imdb `{detail}?header=collapsed#imdb/movie.jsonld?preview=1&card=imdb&titlebar=1`
- instagram `{detail}?header=collapsed#instagram/social-media-posting.jsonld?preview=1&card=instagram&titlebar=1`
- iwork `{detail}?header=collapsed#iwork/downloads.json?preview=1&titlebar=1`
- jsonld `{detail}?header=collapsed#jsonld/graph.jsonld?preview=1&titlebar=1`
- kuaishou `{detail}?header=collapsed#kuaishou/social-media-posting.jsonld?preview=1&card=kuaishou&titlebar=1`
- line `{detail}?header=collapsed#line/social-media-posting.jsonld?preview=1&card=line&titlebar=1`
- linkedin `{detail}?header=collapsed#linkedin/social-media-posting.jsonld?preview=1&card=linkedin&titlebar=1`
- liteparse `{detail}?header=collapsed#liteparse/content.txt?preview=1&titlebar=1`
- mastodon `{detail}?header=collapsed#mastodon/social-media-posting.jsonld?preview=1&card=mastodon&titlebar=1`
- max `{detail}?header=collapsed#max/social-media-posting.jsonld?preview=1&card=max&titlebar=1`
- mediawiki `{detail}?header=collapsed#mediawiki/article.jsonld?preview=1&card=mediawiki&titlebar=1`
- mega `{detail}?header=collapsed#mega/downloads.json?preview=1&titlebar=1`
- microsoft365 `{detail}?header=collapsed#microsoft365/downloads.json?preview=1&titlebar=1`
- miro `{detail}?header=collapsed#miro/downloads.json?preview=1&titlebar=1`
- nextcloud `{detail}?header=collapsed#nextcloud/downloads.json?preview=1&titlebar=1`
- notion `{detail}?header=collapsed#notion/downloads.json?preview=1&titlebar=1`
- onedrive `{detail}?header=collapsed#onedrive/downloads.json?preview=1&titlebar=1`
- opendataloader `{detail}?header=collapsed#opendataloader/content.md?preview=1&titlebar=1`
- opentimestamps `{detail}?header=collapsed#opentimestamps/hashes.json.ots?preview=1&titlebar=1`
- packageregistry `{detail}?header=collapsed#packageregistry/metadata.json?preview=1&titlebar=1`
- papersdl `{detail}?header=collapsed#papersdl/{paper}.pdf?preview=1&titlebar=1`
- parse_dom_outlinks `{detail}?header=collapsed#parse_dom_outlinks/urls.jsonl?preview=1&titlebar=1`
- parse_html_urls `{detail}?header=collapsed#parse_html_urls/urls.jsonl?preview=1&titlebar=1`
- parse_jsonl_urls `{detail}?header=collapsed#parse_jsonl_urls/urls.jsonl?preview=1&titlebar=1`
- parse_netscape_urls `{detail}?header=collapsed#parse_netscape_urls/urls.jsonl?preview=1&titlebar=1`
- parse_rss_urls `{detail}?header=collapsed#parse_rss_urls/urls.jsonl?preview=1&titlebar=1`
- parse_social_urls `{detail}?header=collapsed#parse_social_urls/urls.jsonl?preview=1&titlebar=1`
- parse_txt_urls `{detail}?header=collapsed#parse_txt_urls/urls.jsonl?preview=1&titlebar=1`
- pdf `{detail}?header=collapsed#pdf/output.pdf?preview=1&titlebar=1`
- pinterest `{detail}?header=collapsed#pinterest/social-media-posting.jsonld?preview=1&card=pinterest&titlebar=1`
- podcast_archiver `{detail}?header=collapsed#podcast_archiver/{episode}.mp3?preview=1&titlebar=1`
- protondocs `{detail}?header=collapsed#protondocs/downloads.json?preview=1&titlebar=1`
- protondrive `{detail}?header=collapsed#protondrive/downloads.json?preview=1&titlebar=1`
- qq `{detail}?header=collapsed#qq/social-media-posting.jsonld?preview=1&card=qq&titlebar=1`
- recipes `{detail}?header=collapsed#recipes/recipes.json?preview=1&titlebar=1`
- reddit `{detail}?header=collapsed#reddit/social-media-posting.jsonld?preview=1&card=reddit&titlebar=1`
- redirects `{detail}?header=collapsed#redirects/redirects.jsonl?preview=1&titlebar=1`
- responses `{detail}?header=collapsed#responses/index.jsonl?preview=1&titlebar=1`
- screenshot `{detail}?header=collapsed#screenshot/screenshot.png?preview=1&titlebar=1`
- seo `{detail}?header=collapsed#seo/seo.json?preview=1&titlebar=1`
- sharechat `{detail}?header=collapsed#sharechat/social-media-posting.jsonld?preview=1&card=sharechat&titlebar=1`
- snapchat `{detail}?header=collapsed#snapchat/social-media-posting.jsonld?preview=1&card=snapchat&titlebar=1`
- sourcemaps `{detail}?header=collapsed#sourcemaps/index.json?preview=1&titlebar=1`
- sslcerts `{detail}?header=collapsed#sslcerts/sslcerts.jsonl?preview=1&titlebar=1`
- stackexchange `{detail}?header=collapsed#stackexchange/question.jsonld?preview=1&card=stackexchange&titlebar=1`
- telegram `{detail}?header=collapsed#telegram/social-media-posting.jsonld?preview=1&card=telegram&titlebar=1`
- threads `{detail}?header=collapsed#threads/social-media-posting.jsonld?preview=1&card=threads&titlebar=1`
- tiktok `{detail}?header=collapsed#tiktok/social-media-posting.jsonld?preview=1&card=tiktok&titlebar=1`
- title `{detail}?header=collapsed#title/title.txt?preview=1&titlebar=1`
- tldraw `{detail}?header=collapsed#tldraw/downloads.json?preview=1&titlebar=1`
- tlsnotary `{detail}?header=collapsed#tlsnotary/receipt.json?preview=1&titlebar=1`
- trafilatura `{detail}?header=collapsed#trafilatura/content.txt?preview=1&titlebar=1`
- twitter `{detail}?header=collapsed#twitter/social-media-posting.jsonld?preview=1&card=twitter&titlebar=1`
- vk `{detail}?header=collapsed#vk/social-media-posting.jsonld?preview=1&card=vk&titlebar=1`
- wechat `{detail}?header=collapsed#wechat/social-media-posting.jsonld?preview=1&card=wechat&titlebar=1`
- weibo `{detail}?header=collapsed#weibo/social-media-posting.jsonld?preview=1&card=weibo&titlebar=1`
- wetransfer `{detail}?header=collapsed#wetransfer/downloads.json?preview=1&titlebar=1`
- whatsapp `{detail}?header=collapsed#whatsapp/social-media-posting.jsonld?preview=1&card=whatsapp&titlebar=1`
- xiaohongshu `{detail}?header=collapsed#xiaohongshu/social-media-posting.jsonld?preview=1&card=xiaohongshu&titlebar=1`
- youtube `{detail}?header=collapsed#youtube/social-media-posting.jsonld?preview=1&card=youtube&titlebar=1`
- ytdlp `{detail}?header=collapsed#ytdlp/{track}.webm?preview=1&card=ytdlp&card_time=45&titlebar=1`

## Additional destinations

- Graph map `/admin/core/snapshot/?viewer=graph&folder={folder}&tag={tag}&domain=archivebox.io&q=archivebox&o=-1&p=1#collection?cluster=archivebox.io&center=archivebox.io&map=2&x=0&y=0`
- Graph domain `/admin/core/snapshot/?viewer=graph&folder={folder}&tag={tag}&domain=archivebox.io&q=archivebox&o=-1&p=1#collection?cluster=archivebox.io&zoom=archivebox.io&urlcluster={snapshot_id}&selected={snapshot_id}&all=1&map=2&x=0&y=0`
- Citations with collection lookups `/admin/citationgraph/{snapshot_id}/?previewer_paper=0&previewer_filter=Daher`

## Additional cards

- Graph thumbnail `{files}/_card/{parse_dom_outlinks_result_id}?card=networkgraph&_abx_thumbnail=1`
- Graph detail `{files}/parse_dom_outlinks/urls.jsonl?card=networkgraph&preview=1`
- Responses HTML thumbnail `{files}/_card/{responses_result_id}?card=responses_html&_abx_thumbnail=1`
- Responses HTML thumbnail destination `{detail}?header=collapsed#responses/content.html?card=responses_html`

## Custom thumbnail templates (109)

Use the ArchiveResult ID for the named output. The card frame uses the snapshot’s own origin. On the detail page, the fragment `#<plugin>` selects the corresponding card’s default destination.

- accessibility `{files}/_card/{accessibility_result_id}?_abx_thumbnail=1`
- archivedotorg `{files}/_card/{archivedotorg_result_id}?_abx_thumbnail=1`
- archiveimport `{files}/_card/{archiveimport_result_id}?_abx_thumbnail=1`
- archivewebpage `{files}/_card/{archivewebpage_result_id}?_abx_thumbnail=1`
- bilibili `{files}/_card/{bilibili_result_id}?_abx_thumbnail=1`
- bluesky `{files}/_card/{bluesky_result_id}?_abx_thumbnail=1`
- box `{files}/_card/{box_result_id}?_abx_thumbnail=1`
- caddl `{files}/_card/{caddl_result_id}?_abx_thumbnail=1`
- calendar `{files}/_card/{calendar_result_id}?_abx_thumbnail=1`
- canva `{files}/_card/{canva_result_id}?_abx_thumbnail=1`
- chrome `{files}/_card/{chrome_result_id}?_abx_thumbnail=1`
- chrome_mhtml `{files}/_card/{chrome_mhtml_result_id}?_abx_thumbnail=1`
- citationgraph `{files}/_card/{citationgraph_result_id}?_abx_thumbnail=1`
- claudechrome `{files}/_card/{claudechrome_result_id}?_abx_thumbnail=1`
- claudecode `{files}/_card/{claudecode_result_id}?_abx_thumbnail=1`
- claudecodecleanup `{files}/_card/{claudecodecleanup_result_id}?_abx_thumbnail=1`
- claudecodeextract `{files}/_card/{claudecodeextract_result_id}?_abx_thumbnail=1`
- comments `{files}/_card/{comments_result_id}?_abx_thumbnail=1`
- consolelog `{files}/_card/{consolelog_result_id}?_abx_thumbnail=1`
- defuddle `{files}/_card/{defuddle_result_id}?_abx_thumbnail=1`
- discord `{files}/_card/{discord_result_id}?_abx_thumbnail=1`
- dns `{files}/_card/{dns_result_id}?_abx_thumbnail=1`
- dom `{files}/_card/{dom_result_id}?_abx_thumbnail=1`
- drawio `{files}/_card/{drawio_result_id}?_abx_thumbnail=1`
- dropbox `{files}/_card/{dropbox_result_id}?_abx_thumbnail=1`
- email `{files}/_card/{email_result_id}?_abx_thumbnail=1`
- excalidraw `{files}/_card/{excalidraw_result_id}?_abx_thumbnail=1`
- facebook `{files}/_card/{facebook_result_id}?_abx_thumbnail=1`
- favicon `{files}/_card/{favicon_result_id}?_abx_thumbnail=1`
- figma `{files}/_card/{figma_result_id}?_abx_thumbnail=1`
- forumdl `{files}/_card/{forumdl_result_id}?_abx_thumbnail=1`
- gallerydl `{files}/_card/{gallerydl_result_id}?_abx_thumbnail=1`
- git `{files}/_card/{git_result_id}?_abx_thumbnail=1`
- gitea `{files}/_card/{gitea_result_id}?_abx_thumbnail=1`
- github `{files}/_card/{github_result_id}?_abx_thumbnail=1`
- gitlab `{files}/_card/{gitlab_result_id}?_abx_thumbnail=1`
- googledocs `{files}/_card/{googledocs_result_id}?_abx_thumbnail=1`
- googledrive `{files}/_card/{googledrive_result_id}?_abx_thumbnail=1`
- hashes `{files}/_card/{hashes_result_id}?_abx_thumbnail=1`
- headers `{files}/_card/{headers_result_id}?_abx_thumbnail=1`
- htmltotext `{files}/_card/{htmltotext_result_id}?_abx_thumbnail=1`
- huggingface `{files}/_card/{huggingface_result_id}?_abx_thumbnail=1`
- iclouddrive `{files}/_card/{iclouddrive_result_id}?_abx_thumbnail=1`
- imdb `{files}/_card/{imdb_result_id}?_abx_thumbnail=1`
- instagram `{files}/_card/{instagram_result_id}?_abx_thumbnail=1`
- iwork `{files}/_card/{iwork_result_id}?_abx_thumbnail=1`
- jsonld `{files}/_card/{jsonld_result_id}?_abx_thumbnail=1`
- kuaishou `{files}/_card/{kuaishou_result_id}?_abx_thumbnail=1`
- line `{files}/_card/{line_result_id}?_abx_thumbnail=1`
- linkedin `{files}/_card/{linkedin_result_id}?_abx_thumbnail=1`
- liteparse `{files}/_card/{liteparse_result_id}?_abx_thumbnail=1`
- mastodon `{files}/_card/{mastodon_result_id}?_abx_thumbnail=1`
- max `{files}/_card/{max_result_id}?_abx_thumbnail=1`
- mediawiki `{files}/_card/{mediawiki_result_id}?_abx_thumbnail=1`
- mega `{files}/_card/{mega_result_id}?_abx_thumbnail=1`
- mercury `{files}/_card/{mercury_result_id}?_abx_thumbnail=1`
- microsoft365 `{files}/_card/{microsoft365_result_id}?_abx_thumbnail=1`
- miro `{files}/_card/{miro_result_id}?_abx_thumbnail=1`
- nextcloud `{files}/_card/{nextcloud_result_id}?_abx_thumbnail=1`
- notion `{files}/_card/{notion_result_id}?_abx_thumbnail=1`
- onedrive `{files}/_card/{onedrive_result_id}?_abx_thumbnail=1`
- opendataloader `{files}/_card/{opendataloader_result_id}?_abx_thumbnail=1`
- opentimestamps `{files}/_card/{opentimestamps_result_id}?_abx_thumbnail=1`
- packageregistry `{files}/_card/{packageregistry_result_id}?_abx_thumbnail=1`
- papersdl `{files}/_card/{papersdl_result_id}?_abx_thumbnail=1`
- parse_dom_outlinks `{files}/_card/{parse_dom_outlinks_result_id}?_abx_thumbnail=1`
- parse_html_urls `{files}/_card/{parse_html_urls_result_id}?_abx_thumbnail=1`
- parse_jsonl_urls `{files}/_card/{parse_jsonl_urls_result_id}?_abx_thumbnail=1`
- parse_netscape_urls `{files}/_card/{parse_netscape_urls_result_id}?_abx_thumbnail=1`
- parse_rss_urls `{files}/_card/{parse_rss_urls_result_id}?_abx_thumbnail=1`
- parse_social_urls `{files}/_card/{parse_social_urls_result_id}?_abx_thumbnail=1`
- parse_txt_urls `{files}/_card/{parse_txt_urls_result_id}?_abx_thumbnail=1`
- pdf `{files}/_card/{pdf_result_id}?_abx_thumbnail=1`
- pinterest `{files}/_card/{pinterest_result_id}?_abx_thumbnail=1`
- podcast_archiver `{files}/_card/{podcast_archiver_result_id}?_abx_thumbnail=1`
- protondocs `{files}/_card/{protondocs_result_id}?_abx_thumbnail=1`
- protondrive `{files}/_card/{protondrive_result_id}?_abx_thumbnail=1`
- qq `{files}/_card/{qq_result_id}?_abx_thumbnail=1`
- readability `{files}/_card/{readability_result_id}?_abx_thumbnail=1`
- recipes `{files}/_card/{recipes_result_id}?_abx_thumbnail=1`
- reddit `{files}/_card/{reddit_result_id}?_abx_thumbnail=1`
- redirects `{files}/_card/{redirects_result_id}?_abx_thumbnail=1`
- responses `{files}/_card/{responses_result_id}?_abx_thumbnail=1`
- screenshot `{files}/_card/{screenshot_result_id}?_abx_thumbnail=1`
- seo `{files}/_card/{seo_result_id}?_abx_thumbnail=1`
- sharechat `{files}/_card/{sharechat_result_id}?_abx_thumbnail=1`
- singlefile `{files}/_card/{singlefile_result_id}?_abx_thumbnail=1`
- snapchat `{files}/_card/{snapchat_result_id}?_abx_thumbnail=1`
- sourcemaps `{files}/_card/{sourcemaps_result_id}?_abx_thumbnail=1`
- sslcerts `{files}/_card/{sslcerts_result_id}?_abx_thumbnail=1`
- stackexchange `{files}/_card/{stackexchange_result_id}?_abx_thumbnail=1`
- staticfile `{files}/_card/{staticfile_result_id}?_abx_thumbnail=1`
- telegram `{files}/_card/{telegram_result_id}?_abx_thumbnail=1`
- threads `{files}/_card/{threads_result_id}?_abx_thumbnail=1`
- tiktok `{files}/_card/{tiktok_result_id}?_abx_thumbnail=1`
- title `{files}/_card/{title_result_id}?_abx_thumbnail=1`
- tldraw `{files}/_card/{tldraw_result_id}?_abx_thumbnail=1`
- tlsnotary `{files}/_card/{tlsnotary_result_id}?_abx_thumbnail=1`
- trafilatura `{files}/_card/{trafilatura_result_id}?_abx_thumbnail=1`
- twitter `{files}/_card/{twitter_result_id}?_abx_thumbnail=1`
- vk `{files}/_card/{vk_result_id}?_abx_thumbnail=1`
- wechat `{files}/_card/{wechat_result_id}?_abx_thumbnail=1`
- weibo `{files}/_card/{weibo_result_id}?_abx_thumbnail=1`
- wetransfer `{files}/_card/{wetransfer_result_id}?_abx_thumbnail=1`
- wget `{files}/_card/{wget_result_id}?_abx_thumbnail=1`
- whatsapp `{files}/_card/{whatsapp_result_id}?_abx_thumbnail=1`
- xiaohongshu `{files}/_card/{xiaohongshu_result_id}?_abx_thumbnail=1`
- youtube `{files}/_card/{youtube_result_id}?_abx_thumbnail=1`
- ytdlp `{files}/_card/{ytdlp_result_id}?_abx_thumbnail=1`
