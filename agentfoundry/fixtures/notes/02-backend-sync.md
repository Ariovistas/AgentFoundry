# Backend sync notes (synthetic)

- The nightly sync job runs at 02:00 local time.
- Risk: conflict handling for edits made on two devices is not designed yet.
- Decision: last write wins for the pilot; revisit after feedback.
- Tomas is blocked on staging credentials for the sync bucket.
- Action: Priya must request staging access from the platform team.
- The API rate limit for the pilot is 50 requests per minute per user.
