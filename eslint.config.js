import js from '@eslint/js';
import html from '@html-eslint/eslint-plugin';
import parser from '@html-eslint/parser';
import globals from 'globals';

export default [
  { linterOptions: { noInlineConfig: true } },
  {
    files: ['**/*.html'],
    plugins: {'@html-eslint': html},
    languageOptions: {parser},
    rules: {
      '@html-eslint/no-duplicate-in-head': 'error',
      '@html-eslint/no-duplicate-attrs': 'error',
      '@html-eslint/no-duplicate-id': 'error',
      '@html-eslint/no-duplicate-class': 'error',
      '@html-eslint/require-meta-charset': 'error',
      '@html-eslint/require-meta-viewport': 'error',
      '@html-eslint/require-doctype': 'error',
      '@html-eslint/require-title': 'error',
      '@html-eslint/require-lang': 'error',
      '@html-eslint/require-button-type': 'error',
      '@html-eslint/require-img-alt': 'error',
    },
  },
  {
    files: ['**/*.{js,mjs,cjs}'],
    rules: {
      ...js.configs.recommended.rules,
      'no-await-in-loop': 'error',
      'no-promise-executor-return': 'error',
      'array-callback-return': 'error',
      'no-unmodified-loop-condition': 'error',
      'no-duplicate-imports': 'error',
    },
  },
  { files: ['site/**/*.js'], languageOptions: { globals: globals.browser } },
  { files: ['**/*.mjs', '*.js'], languageOptions: { globals: globals.node } },
];
