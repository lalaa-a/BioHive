// The e2e server runs hosted (playwright.config.ts sets these), so every test also goes through sign-in.
export const OPERATOR = 'e2e-operator-token-0123456789'
export const VIEWER = 'e2e-viewer-token-0123456789'
export const AS_OPERATOR = { authorization: `Bearer ${OPERATOR}` }
