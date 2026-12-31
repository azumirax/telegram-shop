// Older browsers can use a passkey without the JSON convenience methods.
function decode(s: string) {
  return Uint8Array.from(atob(s.replace(/_/g, '/').replace(/-/g, '+')), c => c.charCodeAt(0))
}
function encode(bytes: ArrayBuffer) {
  return btoa(Array.from(new Uint8Array(bytes), n => String.fromCharCode(n)).join(''))
    .replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}
export async function passkey(options: PublicKeyCredentialRequestOptionsJSON, signal: AbortSignal) {
  const key: PublicKeyCredentialRequestOptions = typeof PublicKeyCredential.parseRequestOptionsFromJSON === 'function'
    ? PublicKeyCredential.parseRequestOptionsFromJSON(options)
    : { challenge: decode(options.challenge), rpId: options.rpId, timeout: options.timeout,
      allowCredentials: options.allowCredentials?.map(c => ({ id: decode(c.id), type: 'public-key' })) }
  key.userVerification = 'required'
  const result = await navigator.credentials.get({ publicKey: key, signal })
  if (!(result instanceof PublicKeyCredential)) throw new Error()
  if (typeof result.toJSON === 'function') return result.toJSON()
  const r = result.response as AuthenticatorAssertionResponse
  return { id: result.id, rawId: encode(result.rawId), type: result.type,
    response: { clientDataJSON: encode(r.clientDataJSON), authenticatorData: encode(r.authenticatorData),
      signature: encode(r.signature), userHandle: r.userHandle ? encode(r.userHandle) : null },
    clientExtensionResults: result.getClientExtensionResults() }
}

export async function createPasskey(options: PublicKeyCredentialCreationOptionsJSON, signal: AbortSignal) {
  const key: PublicKeyCredentialCreationOptions = typeof PublicKeyCredential.parseCreationOptionsFromJSON === 'function'
    ? PublicKeyCredential.parseCreationOptionsFromJSON(options)
    : { challenge: decode(options.challenge), rp: options.rp, timeout: options.timeout,
      user: { ...options.user, id: decode(options.user.id) }, pubKeyCredParams: options.pubKeyCredParams,
      authenticatorSelection: options.authenticatorSelection,
      excludeCredentials: options.excludeCredentials?.map(c => ({ id: decode(c.id), type: 'public-key' })) }
  key.authenticatorSelection = { ...key.authenticatorSelection, userVerification: 'required' }
  key.attestation = 'none'
  const result = await navigator.credentials.create({ publicKey: key, signal })
  if (!(result instanceof PublicKeyCredential)) throw new Error()
  if (typeof result.toJSON === 'function') return result.toJSON()
  const r = result.response as AuthenticatorAttestationResponse
  return { id: result.id, rawId: encode(result.rawId), type: result.type,
    response: { clientDataJSON: encode(r.clientDataJSON), attestationObject: encode(r.attestationObject) },
    clientExtensionResults: result.getClientExtensionResults() }
}
