# Gateway 0.6.297 / Owner PWA 0.5.221

- Add autonomous scheduled Intelligence analyses with proposal selection and a daily, UTC-limited update batch.
- Validate selected changes in an isolated workspace and require an unchanged GitHub base before merge.
- Run a dedicated pull-request validation workflow; after merge, wait for the signed Gateway release and PWA deployment workflows before reporting success.
- Record GitHub PR links, failure reasons, merge state and official workflow results in the Gateway batch status.
- Continue delivery through the Gateway's normal signed-release update mechanism; the Intelligence service does not install software on the Gateway.
- Bump the embedded and standalone PWA caches so the published interfaces refresh correctly.
