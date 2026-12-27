# Share sites with other instances

Two indiocdb instances that have the same site can be *peers*. They share:

- the site's records, and the files that either has downloaded
- the texts read from files, summaries, and vectors for search by meaning, so that no model is asked twice
- what the site was asked for, and when

Both may fetch: what each has is merged. Settings, views and decisions about people are not shared.

The examples share the site `bnl-indico` of this instance. Both ends need indiocdb 0.2.0 or later (`indiocdb --version`).

**Before you share:** the peer gets everything of the site, including protected records and the text of protected files. Only add a peer whose user may see it all.

## With another computer

You need to be able to `ssh` there. Give the place of the dataset on that computer:

```
indiocdb peer add bnl-indico hokum:/srv/bv/annexes/bnl-indico
```

This sets up both ends and shares what each has. If hokum has no such site yet, it gets one, with a new dataset at that path. If it has one, the path must be that of its dataset (`indiocdb site add` puts it in `~/.local/share/indiocdb/sites/SITE`).

If the site has another name there:

```
indiocdb peer add bnl-indico hokum:/srv/bv/annexes/bnl --remote-site bnl
```

## With another account on this computer

The same, by ssh to that account:

```
indiocdb peer add bnl-indico yoko@localhost:/home/yoko/.local/share/indiocdb/sites/bnl-indico
```

## With another instance of your own

Give the path of its dataset:

```
indiocdb peer add bnl-indico ~/second/data/indiocdb/sites/bnl-indico
```

If that instance is new and has no datasets yet, say how to run it:

```
indiocdb peer add bnl-indico ~/second/bnl-indico --name second --remote-command \
    "env INDIOCDB_CONFIG=$HOME/second/config.toml XDG_DATA_HOME=$HOME/second/data XDG_CACHE_HOME=$HOME/second/cache indiocdb"
```

## Keep up to date

```
indiocdb peers pull hokum          # bring here what hokum has
indiocdb peers push hokum          # take there what is here
indiocdb peers sync hokum          # both
indiocdb peers sync all            # with every peer
```

A name stands for all the sites shared with that peer; `--site bnl-indico` picks one. To do it every morning, from cron:

```
0 6 * * *  indiocdb peers sync all
```

## Get files

Files are not copied until they are asked for. They then come from a peer that has them, else from the site:

```
indiocdb get 'under:bnl-indico/category/201 type:pdf'
```

To copy all the files that the other end has, up to `limits.file_size`:

```
indiocdb peers pull hokum --files
```

`indiocdb drop` frees files here only.

## See and remove peers

```
indiocdb peer list
indiocdb peer remove hokum
```

Peers are kept in `<host>.toml` beside `config.toml`. Removing one changes nothing at its end, and what was shared stays.

## If it doesn't work

- **"indiocdb doesn't answer"**: the program was not found there, or is too old. Run `indiocdb index` there once with version 0.2.0 or later, so that its dataset tells how to run it, or give `--remote-command '/path/to/indiocdb'`.
- **"it can't reach this instance"**: only this end can pull and push, which is enough. To have the peer do so too, run `peer add` again with `--back me@this-host:/path/of/the/dataset/here`.
- **"has changes that are not committed"**: someone changed files in the dataset by hand. Commit or undo them there.
- **"was not enabled"**: the peer fetches the site from another address than you do. Follow the command in the message if you trust that address.
- `peer add` was interrupted: run it again.
