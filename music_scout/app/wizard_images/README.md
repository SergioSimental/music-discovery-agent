# Setup wizard screenshots

The setup wizard shows a screenshot on a step when a file with that step's name is here. If the file is
missing, the step simply shows no picture, so the wizard works without any of them.

| File | Step | What it should show |
| --- | --- | --- |
| `dashboard.png` | Open the developer dashboard | The dashboard after logging in, with **Create app** circled |
| `create_app.png` | Create your app | The Create app form, with the name, description and Redirect URIs fields and the **Web API** box circled |
| `client_id.png` | Paste your Client ID | The app's Settings page, with the **Client ID** circled (and the Client secret left hidden) |

Keep them about 1200 px wide, PNG. When Spotify changes its dashboard, replace the pictures and update the
words in `../wizard_text.json`; no code needs to change.

Never include a real Client secret, token or anyone's email address in a screenshot.
