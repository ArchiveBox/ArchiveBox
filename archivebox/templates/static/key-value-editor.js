document.querySelectorAll('.key-value-editor').forEach(editor => {
    editor.prefillFromURL = true;

    function isRegexConfigKey(key) {
        return key === 'URL_ALLOWLIST' ||
            key === 'URL_DENYLIST' ||
            key.endsWith('_PATTERN') ||
            key.includes('REGEX');
    }

    function isSimpleFilterPattern(pattern) {
        return /^[\w.*:-]+$/.test(pattern);
    }

    function validateRegexPattern(pattern) {
        if (!pattern || isSimpleFilterPattern(pattern)) {
            return '';
        }

        try {
            new RegExp(pattern);
        } catch (error) {
            return error && error.message ? error.message : 'Invalid regex';
        }
        return '';
    }

    function validateRegexConfig(key, raw, typeName) {
        if (typeName === 'object') {
            var parsed;
            try {
                parsed = JSON.parse(raw);
            } catch (error) {
                return { ok: false, value: raw, message: 'Must be valid JSON' };
            }
            if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
                return { ok: false, value: parsed, message: 'Must be a JSON object' };
            }
            for (var regexKey in parsed) {
                var objectRegexError = validateRegexPattern(regexKey);
                if (objectRegexError) {
                    return { ok: false, value: parsed, message: 'Invalid regex key "' + regexKey + '": ' + objectRegexError };
                }
            }
            return { ok: true, value: parsed, message: '' };
        }

        var patterns = raw.split(/[\n,]+/).map(function(pattern) {
            return pattern.trim();
        }).filter(Boolean);
        for (var i = 0; i < patterns.length; i++) {
            var regexError = validateRegexPattern(patterns[i]);
            if (regexError) {
                return { ok: false, value: raw, message: 'Invalid regex "' + patterns[i] + '": ' + regexError };
            }
        }
        return { ok: true, value: raw, message: '' };
    }

    function validateBinaryValue(raw) {
        if (!raw) {
            return { ok: true, value: raw, message: '' };
        }

        if (/['"`]/.test(raw)) {
            return { ok: false, value: raw, message: 'Binary paths cannot contain quotes' };
        }

        if (/[;&|<>$(){}[\]!]/.test(raw)) {
            return { ok: false, value: raw, message: 'Binary paths can only be a binary name or absolute path' };
        }

        if (raw.startsWith('/')) {
            if (/^[A-Za-z0-9_./+\- ]+$/.test(raw)) {
                return { ok: true, value: raw, message: '' };
            }
            return { ok: false, value: raw, message: 'Absolute paths may only contain path-safe characters' };
        }

        if (/^[A-Za-z0-9_.+-]+$/.test(raw)) {
            return { ok: true, value: raw, message: '' };
        }

        return { ok: false, value: raw, message: 'Enter a binary name like wget or an absolute path like /usr/bin/wget' };
    }

    editor.getMetaForKey = function(key, explicitMeta) {
        let meta = {key, ...explicitMeta};
        if (!explicitMeta) {
            if (key.endsWith('_BINARY')) {
                meta = {key, type: 'string', description: 'Path to binary executable'};
            } else if (isRegexConfigKey(key)) {
                meta = {key, type: 'string', description: 'Regex pattern list'};
            } else {
                return null;
            }
        }
        if (key.endsWith('_BINARY')) {
            meta.example = 'Example: wget or /usr/bin/wget';
        } else if (key.endsWith('_ARGS_EXTRA') || key.endsWith('_ARGS')) {
            meta.example = 'Example: ["--extra-arg"]';
        }
        if (isRegexConfigKey(key)) {
            meta.extra = (meta.type === 'object' || (Array.isArray(meta.type) && meta.type.includes('object')))
                ? ' Expected: JSON object with regex keys.'
                : ' Expected: valid regex.';
        }
        meta.validate = function(raw, typeName) {
            if (typeName && meta && meta.key && isRegexConfigKey(meta.key)) {
                return validateRegexConfig(meta.key, raw, typeName);
            }

            if (typeName === 'string' && meta && meta.key && meta.key.endsWith('_BINARY')) {
                return validateBinaryValue(raw);
            }
        };
        return meta;
    };
});
