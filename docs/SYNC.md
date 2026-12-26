# Automatic sync

`python -m app.sync` makes the documents here match SharePoint, Google Drive or Confluence: new files are
added, changed files become a new version, and files deleted there are deleted here. It needs Postgres and
Redis. Run it from cron or the Kubernetes `CronJob`, or with `--every 900`. Don't run two at the same time.

## sources.json
Point `RAG_SOURCES_FILE` at it. Secrets stay in environment variables; the file only names them.

```json
{"sources": [
  {"name": "policies", "tenant": "acme", "type": "sharepoint", "allowed_groups": ["everyone"],
   "directory_id": "…", "client_id": "…", "client_secret_env": "SHAREPOINT_SECRET",
   "drive_id": "…", "folder": "Policies"},
  {"name": "handbook", "tenant": "acme", "type": "google_drive", "allowed_groups": ["everyone"],
   "folder_id": "…", "service_account_file": "/config/google.json"},
  {"name": "hr-wiki", "tenant": "acme", "type": "confluence", "allowed_groups": ["hr"],
   "base_url": "https://acme.atlassian.net", "space_key": "HR", "email": "bot@acme.example",
   "api_token_env": "CONFLUENCE_TOKEN"}
]}
```

| Source | Access it needs |
|---|---|
| SharePoint | An app registration with `Sites.Selected` (or `Files.Read.All`) as an application permission |
| Google Drive | A service account; share the folder with its email address as Viewer |
| Confluence Cloud | An account that can read the space, and its API token |

**Permissions are not copied from the source.** Every file gets the source's `allowed_groups`, so make one
source per audience and check that nothing in the folder is more confidential than that.

## Good to know
* If listing the source fails, nothing changes. If more than half of the files are gone, nothing is
  deleted, the run exits with an error, and `--confirm-deletes` applies it once you have checked.
* A file that fails is retried on the next run. Unsupported and too large files are skipped.
* An admin's change to one document's readers is kept, until `allowed_groups` changes in the file.
* A document deleted here comes back only when the original changes.
