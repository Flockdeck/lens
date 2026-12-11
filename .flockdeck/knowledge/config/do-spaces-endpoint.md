---
type: Environment Variable
title: DO_SPACES_ENDPOINT
description: S3 endpoint the aws CLI talks to.
resource: packaging/publish-downloads.sh
tags: [config, release]
timestamp: 2026-10-19T00:00:00Z
code_paths: [packaging/publish-downloads.sh]
---
Optional. Without it the script builds the endpoint from `DO_SPACES_REGION`, which comes from the
release secrets.

Optional input of `publish-downloads.sh` ([publish-downloads](../release/publish-downloads.md)).
