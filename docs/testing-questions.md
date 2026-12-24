# Testing real questions

<!-- links:begin (written from tests/scenarios/links.py: a test keeps it in step) -->

| Step | From | To | Join | What joins them | The smallest addition |
| --- | --- | --- | --- | --- | --- |
| request to library | `seerr_requests: tmdb_id, tvdb_id, title` | `radarr_item (hd): tmdb_id, imdb_id, title` | **id** | tmdb_id | none needed |
| request to library | `seerr_requests: tmdb_id, tvdb_id, title` | `sonarr_item: tvdb_id, imdb_id, title` | **id** | tvdb_id | none needed |
| request to viewer | `seerr_requests: requester` | `plex_sessions: user` | **name**: ben, cleo; **none**: anna, dara | the display name; Seerr shows a person's email when they have no display name, and MCParr hides emails | return the account id Seerr holds for the person (plexId or jellyfinUserId, not secret) and the id of the media server's own user in Tautulli, Tracearr and the session lists |
| request to viewer | `seerr_requests: requester` | `tautulli_history: user` | **name**: ben, cleo; **none**: anna | the display name; Seerr shows a person's email when they have no display name, and MCParr hides emails | return the account id Seerr holds for the person (plexId or jellyfinUserId, not secret) and the id of the media server's own user in Tautulli, Tracearr and the session lists |
| request to viewer | `seerr_requests: requester` | `tracearr_history: user` | **name**: ben, cleo; **none**: anna | the display name; Seerr shows a person's email when they have no display name, and MCParr hides emails | return the account id Seerr holds for the person (plexId or jellyfinUserId, not secret) and the id of the media server's own user in Tautulli, Tracearr and the session lists |
| request to viewer | `seerr_requests: requester` | `jellyfin_history: user` | **name**: ben, cleo | the display name; Seerr shows a person's email when they have no display name, and MCParr hides emails (Jellyfin's user names are lower case) | return the account id Seerr holds for the person (plexId or jellyfinUserId, not secret) and the id of the media server's own user in Tautulli, Tracearr and the session lists |
| search to grab | `prowlarr_history: release` | `sonarr_history: release` | **name** | release name | return the download id (the torrent hash) in both histories: each app holds it |
| search to grab | `prowlarr_history: release` | `radarr_history: release` | **name** | release name | return the download id (the torrent hash) in both histories: each app holds it |
| search to grab | `autobrr_releases: name` | `sonarr_history: release` | **name** | release name | autobrr's release has the torrent id of its tracker; Sonarr's history holds the same: return both |
| search to grab | `autobrr_releases: name` | `prowlarr_history: release` | **name** | release name | return the indexer's torrent id in both |
| grab to download | `sonarr_queue: release` | `qbittorrent_torrents: name` | **name** | release name against the torrent's name; MCParr returns no torrent hash | return the download id of the queue item and the torrent's hash (a hash is not a secret) |
| grab to download | `radarr_queue: release` | `qbittorrent_torrents: name` | **name** | release name against the torrent's name; MCParr returns no torrent hash | return the download id of the queue item and the torrent's hash |
| grab to download | `sonarr_queue: release` | `transmission_torrents: name` | **name** | release name | return the download id and the torrent's hash |
| grab to download | `sonarr_queue: release` | `deluge_torrents: name` | **name** | release name | return the download id and the torrent's hash |
| grab to download | `radarr_queue: release` | `transmission_torrents: name` | **name** | release name | return the download id and the torrent's hash |
| grab to download | `sonarr_history: release` | `qbittorrent_torrents: name` | **name** | release name | return the history event's download id and the torrent's hash |
| import to transcode | `radarr_item (hd): tmdb_id, imdb_id, title` | `tdarr_file: file` | **name** | the title inside the file name; tdarr_file needs the whole path, which Radarr does not return | return the file name in Radarr and let tdarr_file take a file name |
| import to transcode | `sonarr_item: tvdb_id, imdb_id, title` | `tdarr_file: file` | **name** | the show's name inside the file name; tdarr_file needs the whole path, which Sonarr does not return | return the file name in Sonarr and let tdarr_file take a file name |
| import to library | `radarr_item (hd): tmdb_id, imdb_id, title` | `plex_item: external_ids, title, show` | **id** | tmdb and imdb ids | none needed |
| import to library | `sonarr_item: tvdb_id, imdb_id, title` | `plex_item: external_ids, title, show` | **name** | the show's name: an episode's Plex ids are its own, not the show's | return the show's ids in plex_item for an episode (its grandparent's guids) |
| import to library | `radarr_item (hd): tmdb_id, imdb_id, title` | `jellyfin_item: external_ids, title` | **id** | tmdb and imdb ids | none needed |
| import to library | `radarr_item (hd): tmdb_id, imdb_id, title` | `emby_item: external_ids, title` | **id** | tmdb and imdb ids | none needed |
| two versions | `radarr_item (hd): tmdb_id, imdb_id, title` | `radarr_item (uhd): tmdb_id, imdb_id, title` | **id** | tmdb and imdb ids: the same film, not which copy | none needed |
| two versions | `radarr_item (hd and uhd): tmdb_id, imdb_id` | `plex_item: media[] (two versions)` | **none** | nothing says which of Plex's versions is which Radarr copy | return the arr instance's file id or quality name next to each of Plex's versions |
| library to viewer | `radarr_item (hd): tmdb_id, imdb_id, title` | `tracearr_history: tmdb_id, imdb_id, tvdb_id, title` | **id** | tmdb and imdb ids | none needed |
| library to viewer | `sonarr_item: tvdb_id, imdb_id, title` | `tracearr_history: tmdb_id, imdb_id, tvdb_id, title` | **id** | tvdb and imdb ids | none needed |
| library to viewer | `plex_item: external_ids, title, show` | `tracearr_history: tmdb_id, imdb_id, tvdb_id, title` | **id**: glass, hard, lantern; **name**: paper | tmdb and imdb ids for a film; a show only by name (Plex's episode ids are not the show's) | return the show's ids in plex_item for an episode |
| library to viewer | `jellyfin_item: external_ids, title` | `tracearr_history: tmdb_id, imdb_id, tvdb_id, title` | **id** | tmdb and imdb ids | none needed |
| library to viewer | `radarr_item (hd): tmdb_id, imdb_id, title` | `tautulli_history: title` | **name** | title; tautulli_history returns no id of the media | return Plex's rating key (and the guids) in tautulli_history |
| library to viewer | `sonarr_item: tvdb_id, imdb_id, title` | `tautulli_history: title` | **name** | the show's name inside the play's title | return Plex's rating key (and the guids) in tautulli_history |
| library to viewer | `plex_item: external_ids, title, show` | `tautulli_history: title` | **name** | title; the rating key is in Tautulli's answer but not in MCParr's | return rating_key in tautulli_history |
| library to viewer | `tautulli_history: title` | `tracearr_history: tmdb_id, imdb_id, tvdb_id, title` | **name** | title | return rating_key in tautulli_history and in tracearr_history |
| monitor to container | `kuma_status: name` | `docker_containers: name` | **name**: plex, qbittorrent, sonarr; **none**: radarr-hd, radarr-uhd | the name, when a person gave the monitor the container's name | no addition: a monitor's name is free text; Kuma's metrics carry no group, address or container |
| container to MCParr instance | `docker_containers: name` | `stack_health: instance, kind` | **name**: plex, qbittorrent, sonarr, tdarr; **none**: radarr-hd, radarr-uhd | the container's name against the instance's kind or name | no addition: MCParr holds no host or port of an instance, so a container's port cannot be matched |
| monitor to MCParr instance | `kuma_status: name` | `stack_health: instance, kind` | **name**: plex, qbittorrent, sonarr; **none**: radarr-hd, radarr-uhd | the monitor's name against the instance's kind or name | no addition: a monitor's name is free text |
| proxy host to app | `npm_proxy_hosts: domain_names` | `stack_health: instance, kind` | **name**: seerr; **none**: plex | the host name, only when it holds the instance's name (8 characters or more) | no addition: MCParr holds no address of an app, and the host's forward address is masked |

<!-- links:end -->
