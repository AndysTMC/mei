/**
 * SPDX-License-Identifier: GPL-3.0-only
 */

export interface LinkTarget {
    label: string;
    url: string;
}

export type UrlValidator = (url: string) => boolean;

const URL_PROTOCOL_RE = /^(https?:|mailto:)/i;
const MARKDOWN_LINK_RE = /\[([^\]\n]+)\]\(((?:\\.|[^()\\\n]|\([^)\n]*\))+)\)/g;
const NON_IMAGE_MARKDOWN_LINK_RE = /(?<!!)\[([^\]\n]+)\]\(((?:\\.|[^()\\\n]|\([^)\n]*\))+)\)/g;

export function inlineMarkup(text: string, sanitize: (url: string) => string | null = sanitizeUrl): string {
    let result = escapePangoText(decodeEntities(text));
    const inlineCodes: string[] = [];
    const escapedCharacters: string[] = [];
    const links: string[] = [];

    result = result.replace(/`([^`]+)`/g, (_match, code: string) => {
        inlineCodes.push(`<tt>${code}</tt>`);
        return makeInlineCodeToken(inlineCodes.length - 1);
    });

    result = result.replace(/\\([\\`*_[\]()#+\-.!|>~])/g, (_match, character: string) => {
        escapedCharacters.push(character);
        return makeEscapedCharacterToken(escapedCharacters.length - 1);
    });

    const restoreEscapes = (value: string): string =>
        value.replace(/@@MEIESC(\d+)@@/g, (_m, index: string) => escapedCharacters[Number.parseInt(index, 10)] ?? '');

    result = result.replace(MARKDOWN_LINK_RE, (_match, label: string, url: string) => {
        const sanitized = sanitize(restoreEscapes(url));
        const formattedLabel = applyEmphasis(label.trim());
        const safeLabel = formattedLabel || (sanitized ? escapePangoText(sanitized) : '') || 'link';
        links.push(sanitized ? `<span underline="single">${safeLabel}</span>` : safeLabel);
        return makeLinkToken(links.length - 1);
    });

    result = result.replace(/&lt;((?:https?:\/\/|mailto:)(?:(?!&(?:lt|gt);)\S)+)&gt;/gi, (match, url: string) => {
        const sanitized = sanitize(restoreEscapes(url));
        if (!sanitized) return match;
        links.push(`<span underline="single">${url}</span>`);
        return makeLinkToken(links.length - 1);
    });

    result = applyEmphasis(result);

    return result
        .replace(/@@MEILINK(\d+)@@/g, (_match, index: string) => links[Number.parseInt(index, 10)] ?? '')
        .replace(/@@MEIESC(\d+)@@/g, (_match, index: string) => escapedCharacters[Number.parseInt(index, 10)] ?? '')
        .replace(/@@MEIINLINE(\d+)@@/g, (_match, index: string) => inlineCodes[Number.parseInt(index, 10)] ?? '');
}

function applyEmphasis(text: string): string {
    return text
        .replace(/\*\*([^\n]+?)\*\*/g, '<b>$1</b>')
        .replace(/~~([^\n]+?)~~/g, '<s>$1</s>')
        .replace(/\*([^*\n]+)\*/g, '<i>$1</i>')
        // Underscores inside a word aren't emphasis (CommonMark): snake_case, XDG_DATA_HOME, a_b in a URL.
        .replace(/(?<![\p{L}\p{N}_])_(?=[^\s_])([^_\n]*?[^\s_])_(?![\p{L}\p{N}_])/gu, '<i>$1</i>');
}

export function extractLinks(text: string, sanitize: (url: string) => string | null = sanitizeUrl): LinkTarget[] {
    const links = new Map<string, LinkTarget>();
    const addLink = (label: string, url: string): void => {
        const sanitized = sanitize(url);
        if (!sanitized || links.has(sanitized)) return;
        links.set(sanitized, {
            label: label.trim() || sanitized,
            url: sanitized,
        });
    };

    for (const match of text.matchAll(NON_IMAGE_MARKDOWN_LINK_RE)) {
        addLink(match[1], match[2]);
    }
    for (const match of text.matchAll(/<((?:https?:\/\/|mailto:)[^>\s]+)>/gi)) {
        addLink(match[1], match[1]);
    }
    for (const match of text.matchAll(/\bhttps?:\/\/[^\s<>)\]]+/gi)) {
        if (typeof match.index === 'number' && isMarkdownLinkUrl(text, match.index)) continue;
        addLink(match[0], match[0]);
    }

    return [...links.values()];
}

function isMarkdownLinkUrl(text: string, urlIndex: number): boolean {
    return /!?\[[^\]\n]*\]\($/.test(text.slice(0, urlIndex));
}

export function sanitizeUrl(url: string, validator: UrlValidator = isValidStandardUrl): string | null {
    const trimmed = decodeEntities(url).trim();
    if (!URL_PROTOCOL_RE.test(trimmed)) return null;
    if (!validator(trimmed)) return null;
    return trimmed;
}

export function decodeEntities(text: string): string {
    return text
        .replace(/&amp;/g, '&')
        .replace(/&lt;/g, '<')
        .replace(/&gt;/g, '>')
        .replace(/&quot;/g, '"')
        .replace(/&#39;/g, "'");
}

export function escapePangoText(text: string): string {
    return text
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');
}

export function stripPangoTags(markup: string): string {
    return markup.replace(/<[^>]+>/g, '');
}

function isValidStandardUrl(url: string): boolean {
    const UrlCtor = (globalThis as unknown as {
        URL?: new (input: string) => { protocol: string };
    }).URL;
    if (UrlCtor) {
        try {
            const parsed = new UrlCtor(url);
            return parsed.protocol === 'http:' || parsed.protocol === 'https:' || parsed.protocol === 'mailto:';
        } catch {
            return false;
        }
    }
    return /^https?:\/\/[^\s/?#]+(?:[/?#][^\s]*)?$/i.test(url) ||
        /^mailto:[^\s@]+@[^\s@]+$/i.test(url);
}

function makeInlineCodeToken(index: number): string {
    return `@@MEIINLINE${index}@@`;
}

function makeEscapedCharacterToken(index: number): string {
    return `@@MEIESC${index}@@`;
}

function makeLinkToken(index: number): string {
    return `@@MEILINK${index}@@`;
}
