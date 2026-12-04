# Gateway 0.6.303

- Scheduled Intelligence history now queries up to seven days of persisted energy, device-event, audit, and automation records from the Gateway data database. Results include their time window and truncation markers; the existing underlying retention policies are unchanged.
- The Debian release now includes a read-only source snapshot of `src`, `tools/solarminer_intelligence_mcp`, and `packaging` under the installed release. Intelligence can read allowlisted source files in bounded chunks and checks the source release against the running package version.
- Scheduled evaluations use one topic-specific history tool and the read-only source tool. History access is unavailable outside a valid scheduled topic.
