# Security policy

Report vulnerabilities privately through the repository's GitHub security
advisory form. Include the affected version, a description and the observed
result. Omit credentials, rules files, personal data and production endpoints.

The server requires Linux and a loopback listener. It checks the peer's
socket owner. Requests marked as coming from a web proxy require a valid
Access token. Shell and guarded CLI tools require an external approval hook.
Keep the hook, rules file and credentials under the operator's control.
