# The wiki

`brain-wiki` shows brain's records in a browser, to read and not to write.
It is for the owner where neither the command line nor an agent is at hand,
and for the day brain is down. The program is `src/brain_wiki.py`, its look
`src/wiki.css`, its NixOS module `nix/wiki.nix`, its tests
`tests/test_wiki.py`.

It asks brain's HTTP interface ([API.md](API.md)) and keeps nothing of its
own but the copy below. Its pages have no script.

| Address | Shows |
|---|---|
| `/` | the text of the start note, tasks due within two weeks, the ten records changed last |
| `/r/REF` | a record: its text, fields, tags, links and what links to it |
| `/all`, `/all/KIND` | every note, task, reference, file and memory by title |
| `/tag/TAG` | the records with a tag |
| `/search?q=&kind=` | brain's search, the first 50; a record found by meaning alone is marked |
| `/text/ID` | the text brain reads in an HTML note |
| `/run/ID` | the page of an HTML note with the frame in it, where `/r/ID` asks first (`askFirst`) |
| `/raw/ID` | an HTML note itself, for the frame in its page only |
| `/file/ID` | the bytes of a file record |

`REF` is anything brain takes for a record; every name but the first leads to
one address, `task:NUMBER` for a task and the id for the rest. A record that
the wiki may not see is answered exactly as one that is not there.

A note may say things of itself in single words (`expected: again`): the
plain values under the prop that has the name of one of its tags are shown
as fields. In the lists of links a record has the tags with it that the page
itself does not have.

Not shown: sessions and their messages, the memory log, people and agents
have no page. A record without a title is in no list (`/v1/titles`). brain
gives at most 500 links with a record, and the page says when it is at that
limit. A note kept in a file has only its title, tags and links here, as in
brain.

## Who sees what

The wiki has a brain token of its own, `readOnly` and with an empty
`clearance`. So brain decides what is seen, and what any hiding tag covers is
not refused by the wiki but unknown to it. Whoever may open the wiki sees
everything else: a record is kept out by giving it a hiding tag.

The wiki does not sign anybody in. It stands behind a proxy that does, and
answers only requests that carry the proxy's secret (`X-Wiki-Proxy-Secret`;
403 without). The name in `X-Auth-Request-User` is used for the log alone.
Whoever takes over the proxy can read what the wiki shows, no more.

It answers GET and HEAD (405 otherwise) for its own host name (421
otherwise). The log has the reader, the path and the status, never the words
of a search.

## What a record may do in the reader's browser

Text is Markdown with raw HTML off. A link leads to a web address, to mail,
within the page, or to a record; anything else is plain text. A picture is
loaded only from `/file/`: one from another site is shown as a link, because
fetching it would tell that site that the page was read.

An HTML note is a program by whoever wrote it. Its page holds it in a frame:

- `sandbox="allow-scripts allow-forms"`, without `allow-same-origin`: it has
  no origin, so no cookie, no storage and no way to the page around it. The
  same words are in its own `Content-Security-Policy`, so the lock holds even
  without the frame.
- `default-src 'none'`, `form-action 'none'` and, where the browser knows it,
  `Connection-Allowlist: ()`: it loads and sends nothing.
- The page around it names the one address the frame may hold, so the note
  cannot lead the frame elsewhere. Asked for in any other way than by a frame
  (`Sec-Fetch-Dest`), `/raw/ID` leads to that page.

This was tried with hostile pages in Chromium 159, Firefox 162 and WebKitGTK
2.54. What remains: in some browsers a page can still send out **its own**
contents, or what is typed into it, by means these policies do not govern; it
can draw a false sign-in; after a click in it, it can overwrite the clipboard;
and a page in an endless loop can hang its tab. The line above the frame says therefore whose page it is. Keep secrets
out of HTML notes, and type none into them.

A page runs as soon as its record is opened; `/text/ID` shows what it says
without running it. With `askFirst`, off by default, a page that was taken
from elsewhere runs only after a click. That is one whose record names a
`source` (`brain add note --html FILE --source URL`): brain knows no other
sign of it, so a foreign page added without its source runs at once. A link straight to
`/run/ID`, in another note or in a mail, runs the page without the question.

## Files

A file record is served when its `location` is a path on this host, inside a
folder named in `files`. What counts is where the opened file is, after
every link. Pictures, sound and film are recognised by their first bytes, not
by what the record says, and served under a policy that runs nothing;
everything else, PDF and HTML included, is a download. Parts of a file can be
asked for, so a film can be wound forward. An SVG picture is shown, and its
scripts do not run.

A hiding tag on a file record hides the record, not the file: another record
that names the same path and has no such tag hands it out. So nothing private
belongs in these folders.

brain's backup holds the records, not these files: the folders need a backup
of their own. There is no limit on size; 200 MB a file is a sensible most.

## The copy

`brain-wiki copy` writes every page the wiki can show, but for flashcards,
into a new folder and then puts it in the old one's place. The server shows it, with a line that
says so and from when it is, only while brain cannot be reached or fails
(5xx), never when brain refuses. Search then finds titles only; files are
still read from their folder.

Every 15 minutes (`copyEvery`) the job reads brain's lists of titles. It
writes the copy anew when a record that a page of it names is no longer there, and otherwise
once a day (`copyHours`), for that asks it for every record: 3,000 took
5,800 requests and 9 minutes on a busy machine, the lists 20 requests and a
second. **So a record that is hidden or removed can be in the copy for up to
15 minutes and the time of writing, and longer while brain is down or the
copy fails; what was only taken out of a text or title, for a day.** What was
written since is not in it. To be rid of the first at once, start
`brain-wiki-copy.service`; of the second, delete `/var/lib/brain-wiki`
before. Leave that folder out of backups: it would keep there what was
removed here.

## Settings

The module writes them. By hand, a JSON file:

| Key | |
|---|---|
| `brain`, `tokenFile` | where brain answers, and the wiki's token |
| `listen` | `address` and `port`: loopback or a private address |
| `origin` | the address readers use, `https://…` |
| `proxySecretFile` | the proxy's secret; `null` answers whoever reaches the port, for a try on loopback |
| `start` | id of the start note |
| `zone` | time zone of the dates |
| `host`, `files` | this host as file records name it, and the folders files may come from |
| `copy`, `copyHours` | the folder of the copy, and how old it may become |
