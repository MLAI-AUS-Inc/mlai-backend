# Company Context sign-in

Company Context uses the [shared MLAI OAuth provider](shared-auth.md) as a
registered client. It has no dedicated authorization server or token endpoint.
The shared provider authenticates active users; Company Context separately
requires current Django superuser status to curate knowledge. See the shared
provider guide for setup, migrations, client registration and testing.

[Chat keeps its current authentication flow](chat-authentication-investigation.md).
