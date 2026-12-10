---
name: apogeus-module
description: How to add or update an Apogeus module.
---

Find a module in modules/ with a similar command or background job. Check its manifest and entry points against the loader in apogeus/modsystem/. Declare the permissions required for the new operation and use the interfaces the core passes to the module.

Verify module loading and command execution in a separate test home. Use temporary data to test error handling and repeated runs.
