# Gemini

Gemini on the web can connect to the same public MCP URL as any other client. Nothing changes on the server: the same `serve` command, policy and profile work, and another client can stay connected at the same time.

This guide records what worked on 30 November 2026 through Gemini Apps Developer Mode.

## Eligibility

According to the [Gemini Apps help page](https://support.google.com/gemini/answer/17209137) at the time:

- You are 18 or older and in the United States.
- You use a personal Google account; work and school accounts were not supported.
- Gemini Apps activity (history) is on. Custom apps stop working when it is off.
- Apps are added at gemini.google.com on the web and then also work in the mobile app.

## Identity provider

Complete [setup.md](../setup.md) first. The API, the user and `allowed_subjects` stay as they are. Register one more client, shown here for Auth0:

1. Create a **Regular Web Application** and keep the default authentication method, Client Secret (Post).
2. On its **Connections** tab, enable the login connection your user signs in with.
3. On the API's **Application Access** tab, allow this application to request `project:read` on behalf of a user.
4. Leave **Allowed Callback URLs** empty for now.

The client secret is entered in Gemini only. Do not put it in the profile or the repository. Dynamic Client Registration was not needed.

## Add the app

1. Open [Developer Mode](https://developers.google.com/connected-apps/mcp/dev-mode/usage) at gemini.google.com/devmode and add an app with your public MCP URL, ending in `/mcp`.
2. Under **Additional settings**, enter the client ID and secret, then connect.
3. The first attempt ends on the provider's page with a callback URL mismatch. Find the exact URL Gemini sent in the provider's log of failed logins, add it to **Allowed Callback URLs**, and save. Auth0 does not accept a wildcard in the path, so the full URL is needed.
4. Connect again and sign in as a user listed in `allowed_subjects`.
5. In a conversation, type `@` and pick the app so that Gemini uses it.

If Google shows its own "403. That's an error." page before the provider's sign-in page appears, the provider has no record of the attempt. This happened twice; the cause was not found. Removing the app and adding it again, with the client ID and secret filled in, worked.

## Behaviour worth knowing

Observed on 30 November 2026.

- **Only the last text block of a result reaches the model**, and `structuredContent` does not. This is why the bridge returns a file's body and its continuation note in one text block.
- **Calls come from Google's servers** with the user agent `Google` and no `Origin` header.
- **Unauthenticated probes are normal.** Gemini sends `HEAD /mcp` without a token and follows the resource metadata from the `401` to find the provider.
- **The tool list is fetched often.** Gemini re-initialised every few tens of seconds during a conversation. Whether a changed description takes effect immediately was not tested.
- **Reads can stop early.** Asked a general question, the model read the first 120 to 140 lines of large files and did not continue. Asked to "read all the relevant code completely", it read every file once.
- **Failure reasons are read.** After `Path is not a directory` the model searched the directory instead.

Developer Mode's event log shows each call, its result and error code, and can re-sync the tool list.

## Privacy

What the tools return goes to Google. Custom apps require activity to be on, so conversations are kept in your Gemini activity. Read Google's privacy terms for Gemini Apps before connecting a private repository.

## Not verified

The regular Connected Apps page, outside Developer Mode, was not used to make a first connection. Once connected in Developer Mode, the app could be used from a normal conversation with `@`.
