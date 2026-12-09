import { classifyApiResult } from './api.js';

const fieldTypes = new Set(['string', 'number', 'integer', 'boolean', 'enum', 'json']);
const decimalNumber = /^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/;

function validField(normalized) {
  return { valid: true, normalized, errors: [] };
}

function invalidField(message) {
  return { valid: false, normalized: undefined, errors: [message] };
}

function isPlainObject(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

function isValidRev(rev, { allowEmpty = false } = {}) {
  return (Number.isSafeInteger(rev) && rev >= 0)
    || (typeof rev === 'string' && (rev.trim() !== '' || (allowEmpty && rev === '')));
}

/** Validate a field descriptor against raw form input, applying its declared default first. */
export function validateField(spec, rawValue) {
  const { type, required = true, min, max, minLength, maxLength, trim = false, values } = spec;
  if (!fieldTypes.has(type)) return invalidField('Unsupported field type.');
  const raw = rawValue ?? spec.default;
  const emptyString = typeof raw === 'string' && (type === 'string' && !trim ? raw === '' : raw.trim() === '');
  if (raw == null || emptyString) {
    return required ? invalidField('This field is required.') : validField(undefined);
  }

  switch (type) {
    case 'string': {
      if (typeof raw !== 'string') return invalidField('Expected text.');
      const text = trim ? raw.trim() : raw;
      if (typeof minLength === 'number' && text.length < minLength) return invalidField(`Use at least ${minLength} characters.`);
      if (typeof maxLength === 'number' && text.length > maxLength) return invalidField(`Use at most ${maxLength} characters.`);
      return validField(text);
    }
    case 'number':
    case 'integer': {
      let number;
      if (typeof raw === 'string') {
        const trimmed = raw.trim();
        if (!decimalNumber.test(trimmed)) return invalidField('Expected a finite number.');
        number = Number(trimmed);
      } else if (typeof raw === 'number') {
        number = raw;
      } else {
        return invalidField('Expected a finite number.');
      }
      if (!Number.isFinite(number)) return invalidField('Expected a finite number.');
      if (type === 'integer' && !Number.isSafeInteger(number)) return invalidField('Expected a safe integer.');
      if (typeof min === 'number' && number < min) return invalidField(`Minimum value is ${min}.`);
      if (typeof max === 'number' && number > max) return invalidField(`Maximum value is ${max}.`);
      return validField(number);
    }
    case 'boolean':
      if (raw === true || raw === 'true') return validField(true);
      if (raw === false || raw === 'false') return validField(false);
      return invalidField('Expected true or false.');
    case 'enum':
      return Array.isArray(values) && values.includes(raw) ? validField(raw) : invalidField('Choose a listed value.');
    case 'json':
      if (typeof raw !== 'string') return invalidField('Expected JSON text.');
      try {
        return validField(JSON.parse(raw));
      } catch {
        return invalidField('Invalid JSON.');
      }
  }
}

export function validateForm(schema, values) {
  const fields = Object.entries(schema).map(([key, spec]) => {
    const raw = values != null && Object.hasOwn(values, key) ? values[key] : undefined;
    return [key, validateField(spec, raw)];
  });
  const normalized = Object.fromEntries(fields.filter(([, field]) => field.valid && field.normalized !== undefined)
    .map(([key, field]) => [key, field.normalized]));
  const errors = Object.fromEntries(fields.filter(([, field]) => !field.valid)
    .map(([key, field]) => [key, field.errors]));
  return { valid: Object.keys(errors).length === 0, normalized, errors };
}

export function createSettingsController({
  api, endpoint, schema, initialRev = null, buildPayload, onSuccess, onStateChange,
}) {
  let state = Object.freeze({ saving: false, dirty: false, rev: initialRev, error: null, status: 'idle' });
  let draftVersion = 0;

  function update(changes) {
    state = Object.freeze({ ...state, ...changes });
    onStateChange?.(state);
  }

  function markDirty() {
    draftVersion++;
    if (!state.dirty) update({ dirty: true });
  }

  function sync({ rev, dirty = false } = {}) {
    if (state.saving) throw new Error('Cannot sync settings while a save is in progress.');
    if (rev !== null && !isValidRev(rev, { allowEmpty: true })) throw new TypeError('Expected a valid revision or null.');
    draftVersion++;
    update({ rev, dirty: Boolean(dirty), error: null, status: 'idle' });
  }

  async function save(values) {
    if (state.saving) return { ok: false, kind: 'busy', status: 0, data: null, error: 'A save is in progress.' };
    const form = validateForm(schema, values);
    if (!form.valid) {
      const error = 'Correct the invalid settings fields.';
      update({ dirty: true, error, status: 'validation' });
      return { ok: false, kind: 'validation', status: 0, data: { errors: form.errors }, error };
    }
    const baseRev = state.rev;
    const submittedVersion = draftVersion;
    try {
      update({ saving: true, dirty: true, error: null, status: 'saving' });
      let payload;
      try {
        const built = buildPayload ? buildPayload(form.normalized) : form.normalized;
        if (!isPlainObject(built)) throw new TypeError('Settings payload must be a plain object.');
        payload = { ...built, expected_rev: baseRev };
      } catch (error) {
        update({ saving: false, error: 'Unable to build the settings payload.', status: 'validation' });
        throw error;
      }
      let result;
      try {
        result = await api.postJson(endpoint, payload);
      } catch {
        result = classifyApiResult(null);
      }
      if (result.ok) {
        const rev = result.data?.rev;
        if (isValidRev(rev)) {
          update({ saving: false, rev, dirty: draftVersion !== submittedVersion, status: 'ok' });
          await onSuccess?.(result, state);
          return result;
        }
        result = { ...result, ok: false, kind: 'http', error: 'Save response did not include a valid revision.' };
      }
      update({ saving: false, error: result.error, status: result.kind });
      return result;
    } finally {
      if (state.saving) update({ saving: false });
    }
  }

  return { get state() { return state; }, markDirty, sync, save };
}
