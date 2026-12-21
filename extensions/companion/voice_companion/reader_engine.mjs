"use strict";

import {createRequire} from "node:module";

const require = createRequire(process.env.VOICE_READER_PACKAGE || new URL("../browser/package.json", import.meta.url));
export const chromium = require("playwright-core").chromium;
