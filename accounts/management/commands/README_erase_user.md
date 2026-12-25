# Erase an account (`erase_user`)

`erase_user` deletes one account and everything that belongs to it. It is for
requests to delete personal data (see the privacy policy at `/privacy/`).

> # ⚠️ `--apply` cannot be undone
>
> There is no confirmation question and no undo: the account, reviews, playlists
> and uploaded files are gone when the command finishes.
>
> **Backups are not touched.** The person's data stays in every existing backup
> until that backup is deleted. If you restore one, **erase the account again**.

```bash
python manage.py erase_user some_username           # only lists what would go
python manage.py erase_user some_username --apply   # erases for good
```

There is no `--dry-run`: listing is what the command does without `--apply`.

## Before `--apply`

1. Run it without `--apply` and check the number, username, email and sign-up
   date in the first line. The username must match exactly.
2. Look at the last line of the list: replies by **other** users under this
   user's reviews disappear together with the reviews.
3. The list contains personal data. Do not paste it into public places.

## What is erased

In one database transaction:

- the account, reviews, replies, votes, watch statuses, playlists, saved
  playlists, achievements, search history and admin log entries;
- replies by other users under the user's reviews, and other people's saves of
  the user's playlists;
- notifications the user received, and those others received about their replies;
- feedback sent from the account **or from its email address**, even as a guest;
- the search documents of the account, its reviews and its playlists;
- failed sign-in records with this username.

After the transaction: the avatar and playlist covers (unless another account or
playlist uses the same file) and the cached ratings of the reviewed titles.

Deleting a user in any other way may not erase anything: `User.delete()` only
hides the account.

## What stays

- Backups, as described above.
- Feedback emails that were already delivered.
- Server logs.
- Session records in the database. They no longer sign anyone in.
- The `/leaders/` page can show the username for up to 5 more minutes (its cache).

## Interrupting

The command needs no network. Interrupted before "Erased …" appears, it normally
leaves the account untouched, because the transaction rolls back. If it stops in
the short moment after the commit, the rows are gone but some files may remain
in `media/`, and a second run cannot find the user. Keep the list from the first
step: it has the file names, so you can delete them by hand.
