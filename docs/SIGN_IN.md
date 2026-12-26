# Company sign-in

People sign in with their company account (OpenID Connect); scripts use API keys. The app checks the
signed token on every request and reads the company, user name and groups from it.

## Microsoft Entra ID
1. Register an app. Under **Authentication** add the platform **Single-page application** with the
   redirect address `https://<your host>/`.
2. Under **Token configuration** add the **groups** claim to the ID token, preferably only
   "groups assigned to the application".
3. Set:

```bash
RAG_OIDC_ISSUER=https://login.microsoftonline.com/<directory id>/v2.0
RAG_OIDC_AUDIENCE=<client id>
RAG_OIDC_CLIENT_ID=<client id>
RAG_OIDC_TENANTS=<directory id>:acme
RAG_ADMIN_GROUPS=<group id>
RAG_EDITOR_GROUPS=<group id>
```

Entra sends group **ids**, so use ids wherever a group is named, also when sharing a document. Someone
in very many groups gets no list from Entra; they then see only documents shared with everyone.

## Other providers
Any provider with a discovery document and RS256 or ES256 tokens works. Change `RAG_OIDC_TENANT_CLAIM`,
`RAG_OIDC_GROUPS_CLAIM` and `RAG_OIDC_USER_CLAIM` if the claims have other names. The web page signs in
without a client secret (PKCE), which Google's web clients don't allow: there you need a sign-in proxy.

## Roles
| Role | Who | Can |
|---|---|---|
| Reader | Everyone who signs in | Ask, and read documents shared with one of their groups |
| Editor | `RAG_EDITOR_GROUPS` | Also upload, update and delete what they can read; share with their own groups |
| Admin | `RAG_ADMIN_GROUPS`, or a `key:tenant` API key | Read everything in the company, change readers, see cost, activity and feedback |

A change of groups takes effect when the person's token is renewed, usually within an hour.
