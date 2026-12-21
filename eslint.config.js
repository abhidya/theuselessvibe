import js from '@eslint/js';
import html from '@html-eslint/eslint-plugin';
import globals from 'globals';

export default [
  { linterOptions: { noInlineConfig: true } },
  {
    ...html.configs['flat/recommended'],
    files: ['**/*.html'],
  },
  {
    ...js.configs.recommended,
    files: ['**/*.{js,mjs,cjs}'],
  },
  { files: ['site/**/*.js'], languageOptions: { globals: globals.browser } },
  { files: ['**/*.mjs', '*.js'], languageOptions: { globals: globals.node } },
];
