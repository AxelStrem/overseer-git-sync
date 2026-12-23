# overseer-git-sync

Keeps the documents of an [Overseer](https://github.com/AxelStrem/Overseer) server in step with a
GitHub repository. It is a workload beside the server, as Overseer's `DEPLOYING.md` describes
("Running things beside Overseer"): its own container, working on the same documents folder.

Every few minutes it:

1. packs the folder's history if it has grown, so the history never fills the disk the documents
   are on;
2. commits whatever changed in the folder;
3. takes in what was pushed to the repository - a document edited on a laptop - and merges it;
4. pushes the result.

Overseer notices a file changed under it within a couple of seconds, so a document that arrives
this way is in the page on its next look.

## The first start

The folder becomes a git repository. Nothing in it is moved, changed or erased: the only files it
writes are `.gitattributes` and `.gitignore`, and to an existing one of either it only adds. Every
document is committed and pushed. The repository should be empty, or hold only a README.

- **Repository empty**: the documents are pushed as its first commit.
- **Repository with files already, folder with documents too**: the two are merged. Neither side
  loses a file; a document both have is merged as below.
- **Repository with documents, folder empty**: the documents are taken from the repository. This
  is how a new server is filled from the history of an old one. A folder that holds any file at
  all, a journal or an image, is merged as above instead.

## Merging

A merge is worked out beside the documents, inside the folder's history, and the folder takes only
the finished result: a document never holds a conflict's markers. When one was written meanwhile,
its new text is recorded and the merge worked out again, three times at most; after that it is
left to the next pass.

A document changed on both sides is merged place by place. Where both added lines at the same
spot - an entry at the end of the same list - both are kept, the server's first. Where both
changed the same lines, the server's lines win, and the log names the document: the remote's
version is still in the history. A merged document that would not read correctly - its blocks no
longer balance - is kept as the server's whole copy. Any other file changed on both sides is
taken from the repository.

`overseer-writes.jsonl`, the server's journal of writes, is only ever appended to, and is merged
by keeping both sides' lines.

A document deleted on the server and changed on the remote, or any other file deleted on the remote
and changed on the server, cannot be decided: the folder is left as it was and the log says so.
Pull the history, resolve it, and push.

## What is kept

Everything in the folder except what `.gitignore` leaves out: the files Overseer is halfway
through writing (`*.tmp`, `*.part`, `*.writing`, `.*.keeping`), lock files, and
`overseer-cache/`. Overseer's undo store hides itself. Add to `.gitignore` to leave out more; a
line of the sync's own that is taken out is put back on the next pass.

A file that cannot be read is left out, and the log names it on every pass until it can be; the
rest is kept and pushed. A folder with a `.git` of its own is another history, whose files are not
in this one: the log names it, and moving that `.git` away has them kept.

GitHub refuses a file over 100 MB anywhere in the history. If one was committed and is smaller or
gone by the next push, the commits not yet pushed are folded into one without it. If it is still
that large, the push fails until it is made smaller.

The history the sync starts is SHA-1, the only format GitHub and most hosts take. A folder that
already had a history in another format (`git rev-parse --show-object-format` says which) could
never push it to them. When the remote says it takes another format than the folder's history,
the sync deletes that history - none of it ever reached the remote - and starts one in the
remote's format from the documents as they are, merges in what the remote holds, and pushes. The
log says so; no document is touched. A remote that does not say its format leaves the history as
it is, and a push that fails for it says so in the log: stop the sync, move the folder's `.git`
somewhere else, and start it again.

## Settings

| Variable | Default | |
| --- | --- | --- |
| `GITHUB_REPO` | - | The repository: `owner/repo`, its page, or its clone address. Empty keeps a local history only. |
| `GITHUB_TOKEN` | - | A token that may write to it (below). |
| `SYNC_EVERY_MINUTES` | `15` | Minutes between syncs, a year at most. |
| `GIT_BRANCH` | `main` | The branch to sync with. |
| `PUID`, `PGID` | the image's own user | The user and group to run as: the same as Overseer's. |
| `TZ` | UTC | The time zone of the commit messages. |
| `SYNC_DOCUMENTS` | `/data` | Where the documents are mounted in the container. |

The token is a [fine-grained token](https://github.com/settings/personal-access-tokens/new) for
that one repository, with **Contents: Read and write** and nothing else. It is read from the
environment whenever git asks for it, and is never written to the folder or to the log; give it
in the template's masked field, not in `GITHUB_REPO`.

## On Unraid

1. On the Docker tab, add
   `https://github.com/AxelStrem/overseer-git-sync` under Template repositories, then add the
   `overseer-git-sync` container.
2. Set **Documents** to the same path as Overseer's (`/mnt/user/appdata/overseer/documents`
   unless you changed it), **PUID** and **PGID** to Overseer's, and fill in `GITHUB_REPO` and
   `GITHUB_TOKEN`.
3. Start it. Its log says what each pass did; the first one pushes every document.
4. With *Auto Update Applications*, it is updated with Overseer, from its own `:latest` tag.

## With Docker Compose

[`docker/compose.yaml`](docker/compose.yaml) runs Overseer and the sync as one stack, sharing the
documents folder. Download it and [`docker/.env.example`](docker/.env.example) into a folder,
then:

```bash
cp .env.example .env    # fill in the Overseer token and admin, GITHUB_REPO and GITHUB_TOKEN
docker compose up -d
docker compose logs -f overseer-git-sync
```

`DOCUMENTS` in `.env` is where the documents live on the host, `./documents` unless you change it.
`PUID` and `PGID` are the user both containers run as, and that folder should belong to that user.
`docker compose pull && docker compose up -d` updates both.

Overseer already running some other way? Add only the sync to its stack:

```yaml
  overseer-git-sync:
    image: ghcr.io/axelstrem/overseer-git-sync:latest
    restart: unless-stopped
    volumes:
      - /mnt/user/appdata/overseer/documents:/data
    environment:
      PUID: "99"
      PGID: "100"
      GITHUB_REPO: you/overseer-documents
      GITHUB_TOKEN: ${GITHUB_TOKEN}
      SYNC_EVERY_MINUTES: "15"
```

## Is it working

The container has a health check, shown as `healthy` or `unhealthy` by `docker ps`,
`docker compose ps` and Unraid's Docker tab. It is unhealthy when:

- three passes in a row failed: the token expired, the repository cannot be reached, or a file
  cannot be read. The documents are still recorded in the folder's own history wherever they can
  be, but some or all of them are not reaching the repository. One good pass makes it healthy
  again;
- no pass has ended for three intervals, and for an hour at least: the sync is stuck.

To see why, and when a pass last went well:

```bash
docker exec overseer-git-sync python -m overseer_git_sync health
```

The log has the same, pass by pass. Nothing is sent to anyone and the container is not restarted:
the state is there for you, or a monitor of yours, to look at. With no `GITHUB_REPO`, only
recording can fail.

When the log says that the remote refuses `GITHUB_TOKEN`, make a new token (above), put it in the
container's settings and apply them. The next pass pushes everything recorded meanwhile.

## By hand

`docker exec overseer-git-sync python -m overseer_git_sync once` makes one pass now and exits with
1 if anything went wrong. It runs as `PUID` and `PGID`, like the sync itself. A pass started while
another runs waits for it.

In older versions this command ran as root and left files of root's in the folder, which the sync
and Overseer may then be unable to write: the log says "insufficient permission for adding an
object". This gives them back, and touches no others; put your own `PUID:PGID` in it:

```bash
docker exec overseer-git-sync find /data -user root -exec chown -h 99:100 {} +
```

A pass that was killed is made good by the next one. A lock that a killed git left in `.git` is
removed once it is ten minutes old, so until then passes may fail, saying that it is there.

## Developing

```bash
pip install pytest
python -m pytest
```

Outside the image it needs git 2.38 or newer. The tests sync against bare repositories on disk.

A tag `v<version>`, matching `pyproject.toml`,
builds the image, tries it, and pushes it to `ghcr.io/axelstrem/overseer-git-sync`.

To release, run the **Release** workflow from the Actions tab and choose patch, minor or major: it
raises the version in `pyproject.toml` and `overseer_git_sync/__init__.py`, commits
`release: <version>` to main, tags it, pushes both, and starts the image on the tag. If main is
protected against pushes from Actions, it stops and says so. By hand, raise the version in both
files, commit, tag `v<version>` and push the commit and the tag.
