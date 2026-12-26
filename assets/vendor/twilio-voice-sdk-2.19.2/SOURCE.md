# Twilio Voice JavaScript SDK 2.19.2

- Package: `@twilio/voice-sdk` 2.19.2 from the npm registry (https://www.npmjs.com/package/@twilio/voice-sdk), license
  Apache-2.0 (`LICENSE.md` in this folder, copied from the package).
- File: `dist/twilio.min.js` of the package, unchanged.
- npm tarball sha1 (registry `dist.shasum`): `636bf744c6fa968f5fe000927011320d870ff5cf`
- npm tarball integrity: `sha512-zD7KLRUtpCKSphIWNHkhGv7+36vFRcvTdq45U0JiDM6EuPWo9hfh9lZlW/ea+J0QhPXMNv+4TrkpFRNHljmrIA==`
- `twilio.min.js` sha256: `7871c12c2644e7cd5083e947c5287f6d09070e55497c5ce46d6e9b6031692674`

Check: `npm pack @twilio/voice-sdk@2.19.2`, then `tar -xzOf twilio-voice-sdk-2.19.2.tgz package/dist/twilio.min.js |
sha256sum`. The bridge serves the file at `/dezurni/sdk.js`; the on-call page uses the global `Twilio.Device`.
