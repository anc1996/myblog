// ==UserScript==
// @name         myblog 网页文章 Markdown 导入助手
// @namespace    https://github.com/anc1996/myblog/userscript
// @version      1.0.9
// @description  兼容 AdGuard / Tampermonkey / 脚本猫：将支持网站的正文转换为 Markdown，支持多页面类型、AI 10 套模板补全、防盗链图片转存与应急选择器热修，创建未发布草稿；请尊重原文版权。
// @author       myblog
// @match        *://blog.csdn.net/*
// @match        *://*.blog.csdn.net/*
// @match        *://www.jianshu.com/p/*
// @match        *://juejin.cn/post/*
// @match        *://zhuanlan.zhihu.com/p/*
// @match        *://www.cnblogs.com/*/p/*
// @match        *://www.cnblogs.com/*/archive/*
// @match        *://www.jb51.net/article/*
// @match        *://blog.51cto.com/u_*
// @match        *://www.pianshen.com/article/*
// @match        *://www.360doc.com/content/*
// @match        *://baijiahao.baidu.com/s?id=*
// @match        *://jingyan.baidu.com/article/*
// @match        *://www.52pojie.cn/thread-*
// @match        *://cloud.tencent.com/developer/article/*
// @match        *://developer.aliyun.com/article/*
// @match        *://huaweicloud.csdn.net/*
// @match        *://www.bilibili.com/read/*
// @match        *://weibo.com/ttarticle/p/show*
// @match        *://www.weibo.com/ttarticle/p/show*
// @match        *://mp.weixin.qq.com/s*
// @match        *://segmentfault.com/*/*
// @match        *://www.qinglite.cn/doc/*
// @match        *://www.manongjc.com/detail*
// @match        *://www.qstheory.cn/*
// @match        *://theory.people.com.cn/*
// @match        *://opinion.people.com.cn/*
// @match        *://finance.people.com.cn/*
// @match        *://society.people.com.cn/*
// @match        *://cpc.people.com.cn/*
// @match        *://politics.people.com.cn/*
// @match        *://www.12371.cn/*
// @match        *://news.12371.cn/*
// @match        *://tougao.12371.cn/gaojian.php*
// @match        *://www.qizhiwang.org.cn/*
// @match        *://www.xuexi.cn/lgpage/detail/*
// @match        *://www.rmlt.com.cn/*
// @match        *://www.banyuetan.org/*
// @match        *://www.dangjian.cn/*
// @match        *://jhsjk.people.cn/article/*
// @match        *://www.gov.cn/*
// @match        *://www.xinhuanet.com/*
// @match        *://*.xinhuanet.com/*
// @match        *://*.news.cn/*
// @match        *://www.mee.gov.cn/*
// @match        *://*.mee.gov.cn/*
// @license      Apache-2.0
// @icon         data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%232563eb' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4'/%3E%3Cpolyline points='17 8 12 3 7 8'/%3E%3Cline x1='12' y1='3' x2='12' y2='15'/%3E%3C/svg%3E
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_xmlhttpRequest
// @grant        GM_setClipboard
// @grant        GM.xmlHttpRequest
// @connect      *
// @run-at       document-idle
// ==/UserScript==

// 本文件由 python scripts/build_userscript.py 自动拼装生成，请勿直接手改！

// 修改站点规则请编辑 tools/userscript/rules/sites.json 后重新运行构建脚本。

(function () {
'use strict';

// ===== tools/userscript/src/vendor/turndown_gfm.js =====
//修复支持表格、代码高亮、删除线、任务列表、checkbox任务
var turndownPluginGfm = (function (exports) {
    'use strict';

    var highlightRegExp = /highlight-(?:text|source)-([a-z0-9]+)/;

    function highlightedCodeBlock(turndownService) {
        turndownService.addRule('highlightedCodeBlock', {


            filter: function (node) {
                var firstChild = node.firstChild;
                return (
                    node.nodeName === 'DIV' &&
                    highlightRegExp.test(node.className) &&
                    firstChild &&
                    firstChild.nodeName === 'PRE'
                )
            },
            replacement: function (content, node, options) {
                var className = node.className || '';
                var language = (className.match(highlightRegExp) || [null, ''])[1];

                return (
                    '\n\n' + options.fence + language + '\n' +
                    node.firstChild.textContent +
                    '\n' + options.fence + '\n\n'
                )
            }
        });
    }

    function strikethrough(turndownService) {
        turndownService.addRule('strikethrough', {
            filter: ['del', 's', 'strike'],
            replacement: function (content) {
                return '~' + content + '~'
            }
        });
    }

    var indexOf = Array.prototype.indexOf;
    var every = Array.prototype.every;
    var rules = {};

    rules.tableCell = {
        filter: ['th', 'td'],
        replacement: function (content, node) {
            return cell(content, node)
        }
    };

    rules.tableRow = {
        filter: 'tr',
        replacement: function (content, node) {
            var borderCells = '';
            var alignMap = { left: ':--', right: '--:', center: ':-:' };

            if (isHeadingRow(node)) {
                for (var i = 0; i < node.childNodes.length; i++) {
                    var border = '---';
                    var align = (
                        node.childNodes[i].getAttribute('align') || ''
                    ).toLowerCase();

                    if (align) border = alignMap[align] || border;

                    borderCells += cell(border, node.childNodes[i]);
                }
            }
            return '\n' + content + (borderCells ? '\n' + borderCells : '')
        }
    };

    rules.table = {
        // Only convert tables with a heading row.
        // Tables with no heading row are kept using `keep` (see below).
        filter: function (node) {
            return node.nodeName === 'TABLE' && isHeadingRow(node.rows[0])
        },

        replacement: function (content) {
            // Ensure there are no blank lines
            content = content.replace('\n\n', '\n');
            return '\n\n' + content + '\n\n'
        }
    };

    rules.tableSection = {
        filter: ['thead', 'tbody', 'tfoot'],
        replacement: function (content) {
            return content
        }
    };

    // A tr is a heading row if:
    // - the parent is a THEAD
    // - or if its the first child of the TABLE or the first TBODY (possibly
    //   following a blank THEAD)
    // - and every cell is a TH
    function isHeadingRow(tr) {
        var parentNode = tr.parentNode;
        return (
            parentNode.nodeName === 'THEAD' ||
            (
                parentNode.firstChild === tr &&
                (parentNode.nodeName === 'TABLE' || isFirstTbody(parentNode)) &&
                every.call(tr.childNodes, function (n) { return n.nodeName === 'TH' })
            )
        )
    }

    function isFirstTbody(element) {
        var previousSibling = element.previousSibling;
        return (
            element.nodeName === 'TBODY' && (
                !previousSibling ||
                (
                    previousSibling.nodeName === 'THEAD' &&
                    /^\s*$/i.test(previousSibling.textContent)
                )
            )
        )
    }

    function cell(content, node) {
        var index = indexOf.call(node.parentNode.childNodes, node);
        var prefix = ' ';
        if (index === 0) prefix = '| ';
        return prefix + content + ' |'
    }

    function tables(turndownService) {
        turndownService.keep(function (node) {
            return node.nodeName === 'TABLE' && !isHeadingRow(node.rows[0])
        });
        for (var key in rules) turndownService.addRule(key, rules[key]);
    }

    function taskListItems(turndownService) {
        turndownService.addRule('taskListItems', {
            filter: function (node) {
                return node.type === 'checkbox' && node.parentNode.nodeName === 'LI'
            },
            replacement: function (content, node) {
                return (node.checked ? '[x]' : '[ ]') + ' '
            }
        });
    }

    function gfm(turndownService) {
        turndownService.use([
            highlightedCodeBlock,
            strikethrough,
            tables,
            taskListItems
        ]);
    }

    exports.gfm = gfm;
    exports.highlightedCodeBlock = highlightedCodeBlock;
    exports.strikethrough = strikethrough;
    exports.tables = tables;
    exports.taskListItems = taskListItems;

    return exports;

}({}));


var TurndownService = (function () {
    'use strict';

    function extend(destination) {
        for (var i = 1; i < arguments.length; i++) {
            var source = arguments[i];
            for (var key in source) {
                if (source.hasOwnProperty(key)) destination[key] = source[key];
            }
        }
        return destination
    }

    function repeat(character, count) {
        return Array(count + 1).join(character)
    }

    function trimLeadingNewlines(string) {
        return string.replace(/^\n*/, '')
    }

    function trimTrailingNewlines(string) {
        // avoid match-at-end regexp bottleneck, see #370
        var indexEnd = string.length;
        while (indexEnd > 0 && string[indexEnd - 1] === '\n') indexEnd--;
        return string.substring(0, indexEnd)
    }

    var blockElements = [
        'ADDRESS', 'ARTICLE', 'ASIDE', 'AUDIO', 'BLOCKQUOTE', 'BODY', 'CANVAS',
        'CENTER', 'DD', 'DIR', 'DIV', 'DL', 'DT', 'FIELDSET', 'FIGCAPTION', 'FIGURE',
        'FOOTER', 'FORM', 'FRAMESET', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'HEADER',
        'HGROUP', 'HR', 'HTML', 'ISINDEX', 'LI', 'MAIN', 'MENU', 'NAV', 'NOFRAMES',
        'NOSCRIPT', 'OL', 'OUTPUT', 'P', 'PRE', 'SECTION', 'TABLE', 'TBODY', 'TD',
        'TFOOT', 'TH', 'THEAD', 'TR', 'UL'
    ];

    function isBlock(node) {
        return is(node, blockElements)
    }

    var voidElements = [
        'AREA', 'BASE', 'BR', 'COL', 'COMMAND', 'EMBED', 'HR', 'IMG', 'INPUT',
        'KEYGEN', 'LINK', 'META', 'PARAM', 'SOURCE', 'TRACK', 'WBR'
    ];

    function isVoid(node) {
        return is(node, voidElements)
    }

    function hasVoid(node) {
        return has(node, voidElements)
    }

    var meaningfulWhenBlankElements = [
        'A', 'TABLE', 'THEAD', 'TBODY', 'TFOOT', 'TH', 'TD', 'IFRAME', 'SCRIPT',
        'AUDIO', 'VIDEO'
    ];

    function isMeaningfulWhenBlank(node) {
        return is(node, meaningfulWhenBlankElements)
    }

    function hasMeaningfulWhenBlank(node) {
        return has(node, meaningfulWhenBlankElements)
    }

    function is(node, tagNames) {
        return tagNames.indexOf(node.nodeName) >= 0
    }

    function has(node, tagNames) {
        return (
            node.getElementsByTagName &&
            tagNames.some(function (tagName) {
                return node.getElementsByTagName(tagName).length
            })
        )
    }

    var rules = {};

    rules.paragraph = {
        filter: 'p',

        replacement: function (content) {
            return '\n\n' + content + '\n\n'
        }
    };

    rules.lineBreak = {
        filter: 'br',

        replacement: function (content, node, options) {
            return options.br + '\n'
        }
    };

    rules.heading = {
        filter: ['h1', 'h2', 'h3', 'h4', 'h5', 'h6'],

        replacement: function (content, node, options) {
            var hLevel = Number(node.nodeName.charAt(1));

            if (options.headingStyle === 'setext' && hLevel < 3) {
                var underline = repeat((hLevel === 1 ? '=' : '-'), content.length);
                return (
                    '\n\n' + content + '\n' + underline + '\n\n'
                )
            } else {
                return '\n\n' + repeat('#', hLevel) + ' ' + content + '\n\n'
            }
        }
    };

    rules.blockquote = {
        filter: 'blockquote',

        replacement: function (content) {
            content = content.replace(/^\n+|\n+$/g, '');
            content = content.replace(/^/gm, '> ');
            return '\n\n' + content + '\n\n'
        }
    };

    rules.list = {
        filter: ['ul', 'ol'],

        replacement: function (content, node) {
            var parent = node.parentNode;
            if (parent.nodeName === 'LI' && parent.lastElementChild === node) {
                return '\n' + content
            } else {
                return '\n\n' + content + '\n\n'
            }
        }
    };

    rules.listItem = {
        filter: 'li',

        replacement: function (content, node, options) {
            content = content
                .replace(/^\n+/, '') // remove leading newlines
                .replace(/\n+$/, '\n') // replace trailing newlines with just a single one
                .replace(/\n/gm, '\n    '); // indent
            var prefix = options.bulletListMarker + '   ';
            var parent = node.parentNode;
            if (parent.nodeName === 'OL') {
                var start = parent.getAttribute('start');
                var index = Array.prototype.indexOf.call(parent.children, node);
                prefix = (start ? Number(start) + index : index + 1) + '.  ';
            }
            return (
                prefix + content + (node.nextSibling && !/\n$/.test(content) ? '\n' : '')
            )
        }
    };

    rules.indentedCodeBlock = {
        filter: function (node, options) {
            return (
                options.codeBlockStyle === 'indented' &&
                node.nodeName === 'PRE' &&
                node.firstChild &&
                node.firstChild.nodeName === 'CODE'
            )
        },

        replacement: function (content, node, options) {
            return (
                '\n\n    ' +
                node.firstChild.textContent.replace(/\n/g, '\n    ') +
                '\n\n'
            )
        }
    };

    rules.fencedCodeBlock = {
        filter: function (node, options) {
            return (
                options.codeBlockStyle === 'fenced' &&
                node.nodeName === 'PRE' &&
                node.firstChild &&
                node.firstChild.nodeName === 'CODE'
            )
        },

        replacement: function (content, node, options) {
            var className = node.firstChild.getAttribute('class') || '';
            var language = (className.match(/language-(\S+)/) || [null, ''])[1];
            var code = node.firstChild.textContent;

            var fenceChar = options.fence.charAt(0);
            var fenceSize = 3;
            var fenceInCodeRegex = new RegExp('^' + fenceChar + '{3,}', 'gm');

            var match;
            while ((match = fenceInCodeRegex.exec(code))) {
                if (match[0].length >= fenceSize) {
                    fenceSize = match[0].length + 1;
                }
            }

            var fence = repeat(fenceChar, fenceSize);

            return (
                '\n\n' + fence + language + '\n' +
                code.replace(/\n$/, '') +
                '\n' + fence + '\n\n'
            )
        }
    };

    rules.horizontalRule = {
        filter: 'hr',

        replacement: function (content, node, options) {
            return '\n\n' + options.hr + '\n\n'
        }
    };

    rules.inlineLink = {
        filter: function (node, options) {
            return (
                options.linkStyle === 'inlined' &&
                node.nodeName === 'A' &&
                node.getAttribute('href')
            )
        },

        replacement: function (content, node) {
            var href = node.getAttribute('href');
            var title = cleanAttribute(node.getAttribute('title'));
            if (title) title = ' "' + title + '"';
            return '[' + content + '](' + href + title + ')'
        }
    };

    rules.referenceLink = {
        filter: function (node, options) {
            return (
                options.linkStyle === 'referenced' &&
                node.nodeName === 'A' &&
                node.getAttribute('href')
            )
        },

        replacement: function (content, node, options) {
            var href = node.getAttribute('href');
            var title = cleanAttribute(node.getAttribute('title'));
            if (title) title = ' "' + title + '"';
            var replacement;
            var reference;

            switch (options.linkReferenceStyle) {
                case 'collapsed':
                    replacement = '[' + content + '][]';
                    reference = '[' + content + ']: ' + href + title;
                    break
                case 'shortcut':
                    replacement = '[' + content + ']';
                    reference = '[' + content + ']: ' + href + title;
                    break
                default:
                    var id = this.references.length + 1;
                    replacement = '[' + content + '][' + id + ']';
                    reference = '[' + id + ']: ' + href + title;
            }

            this.references.push(reference);
            return replacement
        },

        references: [],

        append: function (options) {
            var references = '';
            if (this.references.length) {
                references = '\n\n' + this.references.join('\n') + '\n\n';
                this.references = []; // Reset references
            }
            return references
        }
    };

    rules.emphasis = {
        filter: ['em', 'i'],

        replacement: function (content, node, options) {
            if (!content.trim()) return ''
            return options.emDelimiter + content + options.emDelimiter
        }
    };

    rules.strong = {
        filter: ['strong', 'b'],

        replacement: function (content, node, options) {
            if (!content.trim()) return ''
            return options.strongDelimiter + content + options.strongDelimiter
        }
    };

    rules.code = {
        filter: function (node) {
            var hasSiblings = node.previousSibling || node.nextSibling;
            var isCodeBlock = node.parentNode.nodeName === 'PRE' && !hasSiblings;

            return node.nodeName === 'CODE' && !isCodeBlock
        },

        replacement: function (content) {
            if (!content) return ''
            content = content.replace(/\r?\n|\r/g, ' ');

            var extraSpace = /^`|^ .*?[^ ].* $|`$/.test(content) ? ' ' : '';
            var delimiter = '`';
            var matches = content.match(/`+/gm) || [];
            while (matches.indexOf(delimiter) !== -1) delimiter = delimiter + '`';

            return delimiter + extraSpace + content + extraSpace + delimiter
        }
    };

    rules.image = {
        filter: 'img',

        replacement: function (content, node) {
            var alt = cleanAttribute(node.getAttribute('alt'));
            var src = node.getAttribute('src') || '';
            var title = cleanAttribute(node.getAttribute('title'));
            var titlePart = title ? ' "' + title + '"' : '';
            return src ? '![' + alt + ']' + '(' + src + titlePart + ')' : ''
        }
    };

    function cleanAttribute(attribute) {
        return attribute ? attribute.replace(/(\n+\s*)+/g, '\n') : ''
    }

    /**
     * Manages a collection of rules used to convert HTML to Markdown
     */

    function Rules(options) {
        this.options = options;
        this._keep = [];
        this._remove = [];

        this.blankRule = {
            replacement: options.blankReplacement
        };

        this.keepReplacement = options.keepReplacement;

        this.defaultRule = {
            replacement: options.defaultReplacement
        };

        this.array = [];
        for (var key in options.rules) this.array.push(options.rules[key]);
    }

    Rules.prototype = {
        add: function (key, rule) {
            this.array.unshift(rule);
        },

        keep: function (filter) {
            this._keep.unshift({
                filter: filter,
                replacement: this.keepReplacement
            });
        },

        remove: function (filter) {
            this._remove.unshift({
                filter: filter,
                replacement: function () {
                    return ''
                }
            });
        },

        forNode: function (node) {
            if (node.isBlank) return this.blankRule
            var rule;

            if ((rule = findRule(this.array, node, this.options))) return rule
            if ((rule = findRule(this._keep, node, this.options))) return rule
            if ((rule = findRule(this._remove, node, this.options))) return rule

            return this.defaultRule
        },

        forEach: function (fn) {
            for (var i = 0; i < this.array.length; i++) fn(this.array[i], i);
        }
    };

    function findRule(rules, node, options) {
        for (var i = 0; i < rules.length; i++) {
            var rule = rules[i];
            if (filterValue(rule, node, options)) return rule
        }
        return void 0
    }

    function filterValue(rule, node, options) {
        var filter = rule.filter;
        if (typeof filter === 'string') {
            if (filter === node.nodeName.toLowerCase()) return true
        } else if (Array.isArray(filter)) {
            if (filter.indexOf(node.nodeName.toLowerCase()) > -1) return true
        } else if (typeof filter === 'function') {
            if (filter.call(rule, node, options)) return true
        } else {
            throw new TypeError('`filter` needs to be a string, array, or function')
        }
    }

    /**
     * The collapseWhitespace function is adapted from collapse-whitespace
     * by Luc Thevenard.
     *
     * The MIT License (MIT)
     *
     * Copyright (c) 2014 Luc Thevenard <lucthevenard@gmail.com>
     *
     * Permission is hereby granted, free of charge, to any person obtaining a copy
     * of this software and associated documentation files (the "Software"), to deal
     * in the Software without restriction, including without limitation the rights
     * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
     * copies of the Software, and to permit persons to whom the Software is
     * furnished to do so, subject to the following conditions:
     *
     * The above copyright notice and this permission notice shall be included in
     * all copies or substantial portions of the Software.
     *
     * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
     * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
     * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
     * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
     * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
     * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
     * THE SOFTWARE.
     */

    /**
     * collapseWhitespace(options) removes extraneous whitespace from an the given element.
     *
     * @param {Object} options
     */
    function collapseWhitespace(options) {
        var element = options.element;
        var isBlock = options.isBlock;
        var isVoid = options.isVoid;
        var isPre = options.isPre || function (node) {
            return node.nodeName === 'PRE'
        };

        if (!element.firstChild || isPre(element)) return

        var prevText = null;
        var keepLeadingWs = false;

        var prev = null;
        var node = next(prev, element, isPre);

        while (node !== element) {
            if (node.nodeType === 3 || node.nodeType === 4) { // Node.TEXT_NODE or Node.CDATA_SECTION_NODE
                var text = node.data.replace(/[ \r\n\t]+/g, ' ');

                if ((!prevText || / $/.test(prevText.data)) &&
                    !keepLeadingWs && text[0] === ' ') {
                    text = text.substr(1);
                }

                // `text` might be empty at this point.
                if (!text) {
                    node = remove(node);
                    continue
                }

                node.data = text;

                prevText = node;
            } else if (node.nodeType === 1) { // Node.ELEMENT_NODE
                if (isBlock(node) || node.nodeName === 'BR') {
                    if (prevText) {
                        prevText.data = prevText.data.replace(/ $/, '');
                    }

                    prevText = null;
                    keepLeadingWs = false;
                } else if (isVoid(node) || isPre(node)) {
                    // Avoid trimming space around non-block, non-BR void elements and inline PRE.
                    prevText = null;
                    keepLeadingWs = true;
                } else if (prevText) {
                    // Drop protection if set previously.
                    keepLeadingWs = false;
                }
            } else {
                node = remove(node);
                continue
            }

            var nextNode = next(prev, node, isPre);
            prev = node;
            node = nextNode;
        }

        if (prevText) {
            prevText.data = prevText.data.replace(/ $/, '');
            if (!prevText.data) {
                remove(prevText);
            }
        }
    }

    /**
     * remove(node) removes the given node from the DOM and returns the
     * next node in the sequence.
     *
     * @param {Node} node
     * @return {Node} node
     */
    function remove(node) {
        var next = node.nextSibling || node.parentNode;

        node.parentNode.removeChild(node);

        return next
    }

    /**
     * next(prev, current, isPre) returns the next node in the sequence, given the
     * current and previous nodes.
     *
     * @param {Node} prev
     * @param {Node} current
     * @param {Function} isPre
     * @return {Node}
     */
    function next(prev, current, isPre) {
        if ((prev && prev.parentNode === current) || isPre(current)) {
            return current.nextSibling || current.parentNode
        }

        return current.firstChild || current.nextSibling || current.parentNode
    }

    /*
     * Set up window for Node.js
     */

    var root = (typeof window !== 'undefined' ? window : {});

    /*
     * Parsing HTML strings
     */

    function canParseHTMLNatively() {
        var Parser = root.DOMParser;
        var canParse = false;

        // Adapted from https://gist.github.com/1129031
        // Firefox/Opera/IE throw errors on unsupported types
        try {
            // WebKit returns null on unsupported types
            if (new Parser().parseFromString('', 'text/html')) {
                canParse = true;
            }
        } catch (e) { }

        return canParse
    }

    function createHTMLParser() {
        var Parser = function () { };

        {
            if (shouldUseActiveX()) {
                Parser.prototype.parseFromString = function (string) {
                    var doc = new window.ActiveXObject('htmlfile');
                    doc.designMode = 'on'; // disable on-page scripts
                    doc.open();
                    doc.write(string);
                    doc.close();
                    return doc
                };
            } else {
                Parser.prototype.parseFromString = function (string) {
                    var doc = document.implementation.createHTMLDocument('');
                    doc.open();
                    doc.write(string);
                    doc.close();
                    return doc
                };
            }
        }
        return Parser
    }

    function shouldUseActiveX() {
        var useActiveX = false;
        try {
            document.implementation.createHTMLDocument('').open();
        } catch (e) {
            if (window.ActiveXObject) useActiveX = true;
        }
        return useActiveX
    }

    var HTMLParser = canParseHTMLNatively() ? root.DOMParser : createHTMLParser();

    function RootNode(input, options) {
        var root;
        if (typeof input === 'string') {
            var doc = htmlParser().parseFromString(
                // DOM parsers arrange elements in the <head> and <body>.
                // Wrapping in a custom element ensures elements are reliably arranged in
                // a single element.
                '<x-turndown id="turndown-root">' + input + '</x-turndown>',
                'text/html'
            );
            root = doc.getElementById('turndown-root');
        } else {
            root = input.cloneNode(true);
        }
        collapseWhitespace({
            element: root,
            isBlock: isBlock,
            isVoid: isVoid,
            isPre: options.preformattedCode ? isPreOrCode : null
        });

        return root
    }

    var _htmlParser;
    function htmlParser() {
        _htmlParser = _htmlParser || new HTMLParser();
        return _htmlParser
    }

    function isPreOrCode(node) {
        return node.nodeName === 'PRE' || node.nodeName === 'CODE'
    }

    function Node(node, options) {
        node.isBlock = isBlock(node);
        node.isCode = node.nodeName === 'CODE' || node.parentNode.isCode;
        node.isBlank = isBlank(node);
        node.flankingWhitespace = flankingWhitespace(node, options);
        return node
    }

    function isBlank(node) {
        return (
            !isVoid(node) &&
            !isMeaningfulWhenBlank(node) &&
            /^\s*$/i.test(node.textContent) &&
            !hasVoid(node) &&
            !hasMeaningfulWhenBlank(node)
        )
    }

    function flankingWhitespace(node, options) {
        if (node.isBlock || (options.preformattedCode && node.isCode)) {
            return { leading: '', trailing: '' }
        }

        var edges = edgeWhitespace(node.textContent);

        // abandon leading ASCII WS if left-flanked by ASCII WS
        if (edges.leadingAscii && isFlankedByWhitespace('left', node, options)) {
            edges.leading = edges.leadingNonAscii;
        }

        // abandon trailing ASCII WS if right-flanked by ASCII WS
        if (edges.trailingAscii && isFlankedByWhitespace('right', node, options)) {
            edges.trailing = edges.trailingNonAscii;
        }

        return { leading: edges.leading, trailing: edges.trailing }
    }

    function edgeWhitespace(string) {
        var m = string.match(/^(([ \t\r\n]*)(\s*))(?:(?=\S)[\s\S]*\S)?((\s*?)([ \t\r\n]*))$/);
        return {
            leading: m[1], // whole string for whitespace-only strings
            leadingAscii: m[2],
            leadingNonAscii: m[3],
            trailing: m[4], // empty for whitespace-only strings
            trailingNonAscii: m[5],
            trailingAscii: m[6]
        }
    }

    function isFlankedByWhitespace(side, node, options) {
        var sibling;
        var regExp;
        var isFlanked;

        if (side === 'left') {
            sibling = node.previousSibling;
            regExp = / $/;
        } else {
            sibling = node.nextSibling;
            regExp = /^ /;
        }

        if (sibling) {
            if (sibling.nodeType === 3) {
                isFlanked = regExp.test(sibling.nodeValue);
            } else if (options.preformattedCode && sibling.nodeName === 'CODE') {
                isFlanked = false;
            } else if (sibling.nodeType === 1 && !isBlock(sibling)) {
                isFlanked = regExp.test(sibling.textContent);
            }
        }
        return isFlanked
    }

    var reduce = Array.prototype.reduce;
    var escapes = [
        [/\\/g, '\\\\'],
        [/\*/g, '\\*'],
        [/^-/g, '\\-'],
        [/^\+ /g, '\\+ '],
        [/^(=+)/g, '\\$1'],
        [/^(#{1,6}) /g, '\\$1 '],
        [/`/g, '\\`'],
        [/^~~~/g, '\\~~~'],
        [/\[/g, '\\['],
        [/\]/g, '\\]'],
        [/^>/g, '\\>'],
        [/_/g, '\\_'],
        [/^(\d+)\. /g, '$1\\. ']
    ];

    function TurndownService(options) {
        if (!(this instanceof TurndownService)) return new TurndownService(options)

        var defaults = {
            rules: rules,
            headingStyle: 'setext',
            hr: '* * *',
            bulletListMarker: '*',
            codeBlockStyle: 'fenced',
            fence: '```',
            emDelimiter: '_',
            strongDelimiter: '**',
            linkStyle: 'inlined',
            linkReferenceStyle: 'full',
            br: '  ',
            preformattedCode: false,
            blankReplacement: function (content, node) {
                return node.isBlock ? '\n\n' : ''
            },
            keepReplacement: function (content, node) {
                return node.isBlock ? '\n\n' + node.outerHTML + '\n\n' : node.outerHTML
            },
            defaultReplacement: function (content, node) {
                return node.isBlock ? '\n\n' + content + '\n\n' : content
            }
        };
        this.options = extend({}, defaults, options);
        this.rules = new Rules(this.options);
    }

    TurndownService.prototype = {
        /**
         * The entry point for converting a string or DOM node to Markdown
         * @public
         * @param {String|HTMLElement} input The string or DOM node to convert
         * @returns A Markdown representation of the input
         * @type String
         */

        turndown: function (input) {
            if (!canConvert(input)) {
                throw new TypeError(
                    input + ' is not a string, or an element/document/fragment node.'
                )
            }

            if (input === '') return ''

            var output = process.call(this, new RootNode(input, this.options));
            return postProcess.call(this, output)
        },

        /**
         * Add one or more plugins
         * @public
         * @param {Function|Array} plugin The plugin or array of plugins to add
         * @returns The Turndown instance for chaining
         * @type Object
         */

        use: function (plugin) {
            if (Array.isArray(plugin)) {
                for (var i = 0; i < plugin.length; i++) this.use(plugin[i]);
            } else if (typeof plugin === 'function') {
                plugin(this);
            } else {
                throw new TypeError('plugin must be a Function or an Array of Functions')
            }
            return this
        },

        /**
         * Adds a rule
         * @public
         * @param {String} key The unique key of the rule
         * @param {Object} rule The rule
         * @returns The Turndown instance for chaining
         * @type Object
         */

        addRule: function (key, rule) {
            this.rules.add(key, rule);
            return this
        },

        /**
         * Keep a node (as HTML) that matches the filter
         * @public
         * @param {String|Array|Function} filter The unique key of the rule
         * @returns The Turndown instance for chaining
         * @type Object
         */

        keep: function (filter) {
            this.rules.keep(filter);
            return this
        },

        /**
         * Remove a node that matches the filter
         * @public
         * @param {String|Array|Function} filter The unique key of the rule
         * @returns The Turndown instance for chaining
         * @type Object
         */

        remove: function (filter) {
            this.rules.remove(filter);
            return this
        },

        /**
         * Escapes Markdown syntax
         * @public
         * @param {String} string The string to escape
         * @returns A string with Markdown syntax escaped
         * @type String
         */

        escape: function (string) {
            return escapes.reduce(function (accumulator, escape) {
                return accumulator.replace(escape[0], escape[1])
            }, string)
        }
    };

    /**
     * Reduces a DOM node down to its Markdown string equivalent
     * @private
     * @param {HTMLElement} parentNode The node to convert
     * @returns A Markdown representation of the node
     * @type String
     */

    function process(parentNode) {
        var self = this;
        return reduce.call(parentNode.childNodes, function (output, node) {
            node = new Node(node, self.options);

            var replacement = '';
            if (node.nodeType === 3) {
                replacement = node.isCode ? node.nodeValue : self.escape(node.nodeValue);
            } else if (node.nodeType === 1) {
                replacement = replacementForNode.call(self, node);
            }

            return join(output, replacement)
        }, '')
    }

    /**
     * Appends strings as each rule requires and trims the output
     * @private
     * @param {String} output The conversion output
     * @returns A trimmed version of the ouput
     * @type String
     */

    function postProcess(output) {
        var self = this;
        this.rules.forEach(function (rule) {
            if (typeof rule.append === 'function') {
                output = join(output, rule.append(self.options));
            }
        });

        return output.replace(/^[\t\r\n]+/, '').replace(/[\t\r\n\s]+$/, '')
    }

    /**
     * Converts an element node to its Markdown equivalent
     * @private
     * @param {HTMLElement} node The node to convert
     * @returns A Markdown representation of the node
     * @type String
     */

    function replacementForNode(node) {
        var rule = this.rules.forNode(node);
        var content = process.call(this, node);
        var whitespace = node.flankingWhitespace;
        if (whitespace.leading || whitespace.trailing) content = content.trim();
        return (
            whitespace.leading +
            rule.replacement(content, node, this.options) +
            whitespace.trailing
        )
    }

    /**
     * Joins replacement to the current output with appropriate number of new lines
     * @private
     * @param {String} output The current conversion output
     * @param {String} replacement The string to append to the output
     * @returns Joined output
     * @type String
     */

    function join(output, replacement) {
        var s1 = trimTrailingNewlines(output);
        var s2 = trimLeadingNewlines(replacement);
        var nls = Math.max(output.length - s1.length, replacement.length - s2.length);
        var separator = '\n\n'.substring(0, nls);

        return s1 + separator + s2
    }

    /**
     * Determines whether an input can be converted
     * @private
     * @param {String|HTMLElement} input Describe this parameter
     * @returns Describe what it returns
     * @type String|Object|Array|Boolean|Number
     */

    function canConvert(input) {
        return (
            input != null && (
                typeof input === 'string' ||
                (input.nodeType && (
                    input.nodeType === 1 || input.nodeType === 9 || input.nodeType === 11
                ))
            )
        )
    }

    return TurndownService;

}());

// ===== tools/userscript/rules/sites.json =====
const SITE_RULES_CONFIG = {
  "schema_version": 1,
  "version": "1.0.9",
  "default_image_attrs": [
    "data-original",
    "data-actualsrc",
    "data-src",
    "data-lazy-src",
    "src"
  ],
  "default_remove_selectors": [
    "script",
    "style",
    "noscript",
    "iframe",
    "nav",
    "footer",
    "aside",
    "ul.pre-numbering",
    ".hljs-ln-numbers",
    ".line-numbers-rows",
    ".copy-code-btn",
    ".code-copy",
    ".hljs-button"
  ],
  "sites": [
    {
      "id": "csdn",
      "name": "CSDN 博客",
      "matches": [
        "*://blog.csdn.net/*",
        "*://*.blog.csdn.net/*"
      ],
      "hosts": [
        "blog.csdn.net"
      ],
      "variants": [
        {
          "name": "CSDN 标准文章",
          "contentSelectors": [
            "article.baidu_pl",
            "#content_views"
          ],
          "titleSelectors": [
            "#articleContentId",
            "h1.title-article"
          ],
          "cutTitle": "_"
        }
      ]
    },
    {
      "id": "jianshu",
      "name": "简书",
      "matches": [
        "*://www.jianshu.com/p/*"
      ],
      "hosts": [
        "www.jianshu.com"
      ],
      "variants": [
        {
          "name": "简书正文",
          "contentSelectors": [
            "article._2rhmJa",
            "article"
          ],
          "titleSelectors": [
            "h1._1RuRku",
            "h1"
          ],
          "cutTitle": " - "
        }
      ]
    },
    {
      "id": "juejin",
      "name": "稀土掘金",
      "matches": [
        "*://juejin.cn/post/*"
      ],
      "hosts": [
        "juejin.cn"
      ],
      "variants": [
        {
          "name": "掘金文章",
          "contentSelectors": [
            ".article-viewer.markdown-body.result",
            "#article-root",
            ".markdown-body"
          ],
          "titleSelectors": [
            "h1.article-title",
            "h1"
          ],
          "cutTitle": " - "
        }
      ]
    },
    {
      "id": "zhihu_zhuanlan",
      "name": "知乎专栏",
      "matches": [
        "*://zhuanlan.zhihu.com/p/*"
      ],
      "hosts": [
        "zhuanlan.zhihu.com"
      ],
      "variants": [
        {
          "name": "知乎专栏文章",
          "contentSelectors": [
            ".Post-RichTextContainer",
            ".RichText.ztext"
          ],
          "titleSelectors": [
            "h1.Post-Title",
            "h1"
          ],
          "cutTitle": " - "
        }
      ]
    },
    {
      "id": "cnblogs",
      "name": "博客园",
      "matches": [
        "*://www.cnblogs.com/*/p/*",
        "*://www.cnblogs.com/*/archive/*"
      ],
      "hosts": [
        "www.cnblogs.com"
      ],
      "variants": [
        {
          "name": "博客园正文",
          "contentSelectors": [
            "#cnblogs_post_body"
          ],
          "titleSelectors": [
            "#cb_post_title_url",
            "h1.postTitle"
          ],
          "cutTitle": " - "
        }
      ]
    },
    {
      "id": "jb51",
      "name": "脚本之家",
      "matches": [
        "*://www.jb51.net/article/*"
      ],
      "hosts": [
        "www.jb51.net"
      ],
      "variants": [
        {
          "name": "脚本之家正文",
          "contentSelectors": [
            "#content"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": "_"
        }
      ]
    },
    {
      "id": "51cto",
      "name": "51CTO 博客",
      "matches": [
        "*://blog.51cto.com/u_*"
      ],
      "hosts": [
        "blog.51cto.com"
      ],
      "variants": [
        {
          "name": "51CTO 正文",
          "contentSelectors": [
            "#result",
            ".article-content-wrap"
          ],
          "titleSelectors": [
            "h1.title-content",
            "h1"
          ],
          "cutTitle": "_"
        }
      ]
    },
    {
      "id": "pianshen",
      "name": "程序员大本营",
      "matches": [
        "*://www.pianshen.com/article/*"
      ],
      "hosts": [
        "www.pianshen.com"
      ],
      "variants": [
        {
          "name": "程序员大本营正文",
          "contentSelectors": [
            ".blogpost-body"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": " - "
        }
      ]
    },
    {
      "id": "360doc",
      "name": "360doc 个人图书馆",
      "matches": [
        "*://www.360doc.com/content/*"
      ],
      "hosts": [
        "www.360doc.com"
      ],
      "variants": [
        {
          "name": "360doc 正文",
          "contentSelectors": [
            "#artContent"
          ],
          "titleSelectors": [
            "#titiletext",
            "h2#titiletext",
            "h1"
          ],
          "cutTitle": ""
        }
      ]
    },
    {
      "id": "baijiahao",
      "name": "百家号",
      "matches": [
        "*://baijiahao.baidu.com/s?id=*"
      ],
      "hosts": [
        "baijiahao.baidu.com"
      ],
      "variants": [
        {
          "name": "百家号文章",
          "contentSelectors": [
            "div[data-testid='article']",
            ".article-content"
          ],
          "titleSelectors": [
            "h1",
            ".index-module_articleTitle_28fPT"
          ],
          "cutTitle": ""
        }
      ]
    },
    {
      "id": "baidu_jingyan",
      "name": "百度经验",
      "matches": [
        "*://jingyan.baidu.com/article/*"
      ],
      "hosts": [
        "jingyan.baidu.com"
      ],
      "variants": [
        {
          "name": "百度经验正文",
          "contentSelectors": [
            ".exp-content-outer"
          ],
          "titleSelectors": [
            "h1.exp-title-h1",
            "h1"
          ],
          "cutTitle": "-"
        }
      ]
    },
    {
      "id": "52pojie",
      "name": "吾爱破解",
      "matches": [
        "*://www.52pojie.cn/thread-*"
      ],
      "hosts": [
        "www.52pojie.cn"
      ],
      "variants": [
        {
          "name": "吾爱破解主楼",
          "contentSelectors": [
            ".t_f"
          ],
          "titleSelectors": [
            "#thread_subject",
            "h1"
          ],
          "cutTitle": " - "
        }
      ]
    },
    {
      "id": "tencent_cloud",
      "name": "腾讯云开发者社区",
      "matches": [
        "*://cloud.tencent.com/developer/article/*"
      ],
      "hosts": [
        "cloud.tencent.com"
      ],
      "variants": [
        {
          "name": "腾讯云正文",
          "contentSelectors": [
            ".mod-content__markdown",
            ".J-articlePanel"
          ],
          "titleSelectors": [
            "h1.article-title",
            "h1"
          ],
          "cutTitle": "-"
        }
      ]
    },
    {
      "id": "aliyun_developer",
      "name": "阿里云开发者社区",
      "matches": [
        "*://developer.aliyun.com/article/*"
      ],
      "hosts": [
        "developer.aliyun.com"
      ],
      "variants": [
        {
          "name": "阿里云正文",
          "contentSelectors": [
            ".content-wrapper",
            ".article-inner"
          ],
          "titleSelectors": [
            "h1.article-title",
            "h1"
          ],
          "cutTitle": "-"
        }
      ]
    },
    {
      "id": "huaweicloud_csdn",
      "name": "华为云 CSDN 社区",
      "matches": [
        "*://huaweicloud.csdn.net/*"
      ],
      "hosts": [
        "huaweicloud.csdn.net"
      ],
      "variants": [
        {
          "name": "华为云社区正文",
          "contentSelectors": [
            ".main-content"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": "_"
        }
      ]
    },
    {
      "id": "bilibili_read",
      "name": "哔哩哔哩专栏",
      "matches": [
        "*://www.bilibili.com/read/*"
      ],
      "hosts": [
        "www.bilibili.com"
      ],
      "variants": [
        {
          "name": "B站专栏正文",
          "contentSelectors": [
            "#read-article-holder",
            ".article-holder"
          ],
          "titleSelectors": [
            "h1.title",
            "h1"
          ],
          "cutTitle": " - "
        }
      ]
    },
    {
      "id": "weibo_ttarticle",
      "name": "微博头条文章",
      "matches": [
        "*://weibo.com/ttarticle/p/show*",
        "*://www.weibo.com/ttarticle/p/show*"
      ],
      "hosts": [
        "weibo.com",
        "www.weibo.com"
      ],
      "variants": [
        {
          "name": "微博头条正文",
          "contentSelectors": [
            ".main_editor",
            ".WB_editor_iframe_new"
          ],
          "titleSelectors": [
            ".title",
            "h1"
          ],
          "cutTitle": ""
        }
      ]
    },
    {
      "id": "weixin_mp",
      "name": "微信公众号文章",
      "matches": [
        "*://mp.weixin.qq.com/s*"
      ],
      "hosts": [
        "mp.weixin.qq.com"
      ],
      "variants": [
        {
          "name": "微信公众号正文",
          "contentSelectors": [
            "#js_content"
          ],
          "titleSelectors": [
            "#activity-name",
            "h1"
          ],
          "cutTitle": "",
          "dateSelectors": [
            "#publish_time"
          ]
        }
      ],
      "imageAttrs": [
        "data-src",
        "data-original",
        "src"
      ],
      "cutoffFooterPatterns": [
        "本微信平台部分图片与视频可能源于网络[，,、\\s]*如涉(?:权属争议|侵权)[，,、\\s]*联系即删"
      ],
      "trimSignatureDividers": true
    },
    {
      "id": "segmentfault",
      "name": "SegmentFault 思否",
      "matches": [
        "*://segmentfault.com/*/*"
      ],
      "hosts": [
        "segmentfault.com"
      ],
      "variants": [
        {
          "name": "思否文章正文",
          "contentSelectors": [
            ".article.fmt.article-content",
            "article.article"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": "- SegmentFault 思否"
        }
      ]
    },
    {
      "id": "qinglite",
      "name": "轻识",
      "matches": [
        "*://www.qinglite.cn/doc/*"
      ],
      "hosts": [
        "www.qinglite.cn"
      ],
      "variants": [
        {
          "name": "轻识正文",
          "contentSelectors": [
            ".markdown-body"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": "-"
        }
      ]
    },
    {
      "id": "manongjc",
      "name": "码农教程",
      "matches": [
        "*://www.manongjc.com/detail*"
      ],
      "hosts": [
        "www.manongjc.com"
      ],
      "variants": [
        {
          "name": "码农教程正文",
          "contentSelectors": [
            "#code_example"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": " - "
        }
      ]
    },
    {
      "id": "qstheory",
      "name": "求是网",
      "matches": [
        "*://www.qstheory.cn/*"
      ],
      "hosts": [
        "www.qstheory.cn"
      ],
      "variants": [
        {
          "name": "求是网正文",
          "contentSelectors": [
            ".highlight",
            ".content",
            "#Content"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": ""
        }
      ]
    },
    {
      "id": "people_theory_opinion",
      "name": "人民网（理论/观点频道）",
      "matches": [
        "*://theory.people.com.cn/*",
        "*://opinion.people.com.cn/*"
      ],
      "hosts": [
        "theory.people.com.cn",
        "opinion.people.com.cn"
      ],
      "variants": [
        {
          "name": "人民网专栏新版",
          "contentSelectors": [
            ".show_text"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": "--"
        },
        {
          "name": "人民网传统正文版",
          "contentSelectors": [
            "#rm_txt_zw"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": " --"
        },
        {
          "name": "人民网历史旧版",
          "contentSelectors": [
            ".rm_txt_con.cf"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": " --"
        }
      ]
    },
    {
      "id": "people_channels",
      "name": "人民网（财经/社会/党网/时政）",
      "matches": [
        "*://finance.people.com.cn/*",
        "*://society.people.com.cn/*",
        "*://cpc.people.com.cn/*",
        "*://politics.people.com.cn/*"
      ],
      "hosts": [
        "finance.people.com.cn",
        "society.people.com.cn",
        "cpc.people.com.cn",
        "politics.people.com.cn"
      ],
      "variants": [
        {
          "name": "人民网通用正文",
          "contentSelectors": [
            "#rm_txt_zw",
            ".show_text",
            ".rm_txt_con.cf"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": "--"
        }
      ]
    },
    {
      "id": "12371_gcdy",
      "name": "共产党员网",
      "matches": [
        "*://www.12371.cn/*",
        "*://news.12371.cn/*",
        "*://tougao.12371.cn/gaojian.php*"
      ],
      "hosts": [
        "www.12371.cn",
        "news.12371.cn",
        "tougao.12371.cn"
      ],
      "variants": [
        {
          "name": "共产党员网正文",
          "contentSelectors": [
            "#font_area"
          ],
          "titleSelectors": [
            "h1.big_title",
            "h1"
          ],
          "cutTitle": "_"
        }
      ]
    },
    {
      "id": "qizhiwang",
      "name": "旗帜网",
      "matches": [
        "*://www.qizhiwang.org.cn/*"
      ],
      "hosts": [
        "www.qizhiwang.org.cn"
      ],
      "variants": [
        {
          "name": "旗帜网正文",
          "contentSelectors": [
            ".w1200.flag-text-con.clearfix"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": "--旗帜网"
        }
      ]
    },
    {
      "id": "xuexi",
      "name": "学习强国",
      "matches": [
        "*://www.xuexi.cn/lgpage/detail/*"
      ],
      "hosts": [
        "www.xuexi.cn"
      ],
      "variants": [
        {
          "name": "学习强国文章",
          "contentSelectors": [
            ".render-detail-article-content"
          ],
          "titleSelectors": [
            ".render-detail-title",
            "h1"
          ],
          "cutTitle": ""
        }
      ]
    },
    {
      "id": "rmlt",
      "name": "人民论坛网",
      "matches": [
        "*://www.rmlt.com.cn/*"
      ],
      "hosts": [
        "www.rmlt.com.cn"
      ],
      "variants": [
        {
          "name": "人民论坛正文",
          "contentSelectors": [
            ".article-content"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": "_"
        }
      ]
    },
    {
      "id": "banyuetan",
      "name": "半月谈",
      "matches": [
        "*://www.banyuetan.org/*"
      ],
      "hosts": [
        "www.banyuetan.org"
      ],
      "variants": [
        {
          "name": "半月谈正文",
          "contentSelectors": [
            "#detail_content"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": "-半月谈"
        }
      ]
    },
    {
      "id": "dangjian",
      "name": "党建网",
      "matches": [
        "*://www.dangjian.cn/*"
      ],
      "hosts": [
        "www.dangjian.cn"
      ],
      "variants": [
        {
          "name": "党建网正文",
          "contentSelectors": [
            "#tex.article",
            ".article"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": ""
        }
      ]
    },
    {
      "id": "jhsjk_people",
      "name": "重要讲话数据库",
      "matches": [
        "*://jhsjk.people.cn/article/*"
      ],
      "hosts": [
        "jhsjk.people.cn"
      ],
      "variants": [
        {
          "name": "讲话数据库正文",
          "contentSelectors": [
            ".d2txt_con.clearfix"
          ],
          "titleSelectors": [
            ".d2txt > h1",
            "h1"
          ],
          "cutTitle": "",
          "dateSelectors": [
            ".d2txt_1"
          ]
        }
      ]
    },
    {
      "id": "gov_cn",
      "name": "中国政府网",
      "matches": [
        "*://www.gov.cn/*"
      ],
      "hosts": [
        "www.gov.cn"
      ],
      "variants": [
        {
          "name": "中国政府网正文",
          "contentSelectors": [
            "#UCAP-CONTENT",
            ".pages_content"
          ],
          "titleSelectors": [
            "#ti",
            "h1"
          ],
          "cutTitle": "_"
        }
      ]
    },
    {
      "id": "xinhuanet",
      "name": "新华网",
      "matches": [
        "*://www.xinhuanet.com/*",
        "*://*.xinhuanet.com/*",
        "*://*.news.cn/*"
      ],
      "hosts": [
        "xinhuanet.com",
        "news.cn"
      ],
      "variants": [
        {
          "name": "新华网标准正文",
          "contentSelectors": [
            "#detailContent"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": "-新华网"
        },
        {
          "name": "新华网历史详情",
          "contentSelectors": [
            "#detail"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": "-新华网"
        },
        {
          "name": "新华网宽屏主内容",
          "contentSelectors": [
            "#content"
          ],
          "titleSelectors": [
            "h1"
          ],
          "cutTitle": "-新华网"
        },
        {
          "name": "新华网专栏版",
          "contentSelectors": [
            ".main-content"
          ],
          "titleSelectors": [
            ".title",
            "h1"
          ],
          "cutTitle": "-新华网"
        }
      ]
    },
    {
      "id": "mee_gov",
      "name": "生态环境部",
      "matches": [
        "*://www.mee.gov.cn/*",
        "*://*.mee.gov.cn/*"
      ],
      "hosts": [
        "mee.gov.cn"
      ],
      "variants": [
        {
          "name": "生态环境部标准正文",
          "contentSelectors": [
            ".TRS_Editor"
          ],
          "titleSelectors": [
            ".neiright_Title",
            "h1"
          ],
          "cutTitle": "_中华人民共和国生态环境部"
        },
        {
          "name": "生态环境部通用正文",
          "contentSelectors": [
            ".neiright_Content"
          ],
          "titleSelectors": [
            ".neiright_Title",
            "h1"
          ],
          "cutTitle": "_中华人民共和国生态环境部"
        }
      ]
    }
  ]
};

// ===== tools/userscript/src/core/sha256.js =====
// SHA-256 计算工具：优先使用 WebCrypto，在 http:// 非安全上下文自动回退纯 JS 实现（FIPS 180-4）
function _pureJsSha256Hex(uint8Bytes) {
    const K = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
    ];
    const H = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];
    const len = uint8Bytes.length;
    const bitLenHi = Math.floor(len / 0x20000000);
    const bitLenLo = (len << 3) >>> 0;
    const paddedLen = ((len + 9 + 63) >> 6) << 6;
    const padded = new Uint8Array(paddedLen);
    padded.set(uint8Bytes);
    padded[len] = 0x80;
    const dv = new DataView(padded.buffer);
    dv.setUint32(paddedLen - 8, bitLenHi, false);
    dv.setUint32(paddedLen - 4, bitLenLo, false);

    const W = new Uint32Array(64);
    const ror = (x, n) => (x >>> n) | (x << (32 - n));
    for (let offset = 0; offset < paddedLen; offset += 64) {
        for (let i = 0; i < 16; i += 1) W[i] = dv.getUint32(offset + i * 4, false);
        for (let i = 16; i < 64; i += 1) {
            const s0 = ror(W[i - 15], 7) ^ ror(W[i - 15], 18) ^ (W[i - 15] >>> 3);
            const s1 = ror(W[i - 2], 17) ^ ror(W[i - 2], 19) ^ (W[i - 2] >>> 10);
            W[i] = (W[i - 16] + s0 + W[i - 7] + s1) >>> 0;
        }
        let [a, b, c, d, e, f, g, h] = H;
        for (let i = 0; i < 64; i += 1) {
            const S1 = ror(e, 6) ^ ror(e, 11) ^ ror(e, 25);
            const ch = (e & f) ^ ((~e) & g);
            const t1 = (h + S1 + ch + K[i] + W[i]) >>> 0;
            const S0 = ror(a, 2) ^ ror(a, 13) ^ ror(a, 22);
            const maj = (a & b) ^ (a & c) ^ (b & c);
            const t2 = (S0 + maj) >>> 0;
            h = g; g = f; f = e; e = (d + t1) >>> 0;
            d = c; c = b; b = a; a = (t1 + t2) >>> 0;
        }
        H[0] = (H[0] + a) >>> 0; H[1] = (H[1] + b) >>> 0; H[2] = (H[2] + c) >>> 0; H[3] = (H[3] + d) >>> 0;
        H[4] = (H[4] + e) >>> 0; H[5] = (H[5] + f) >>> 0; H[6] = (H[6] + g) >>> 0; H[7] = (H[7] + h) >>> 0;
    }
    return H.map((v) => v.toString(16).padStart(8, '0')).join('');
}

async function sha256Hex(buffer) {
    const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
    if (typeof crypto !== 'undefined' && crypto.subtle && typeof crypto.subtle.digest === 'function') {
        try {
            const digest = await crypto.subtle.digest('SHA-256', bytes);
            return [...new Uint8Array(digest)].map((v) => v.toString(16).padStart(2, '0')).join('');
        } catch (_err) {
            // 非安全上下文或受限环境自动降级纯 JS 实现
        }
    }
    return _pureJsSha256Hex(bytes);
}

function uuidV4() {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
        return crypto.randomUUID();
    }
    const bytes = new Uint8Array(16);
    if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
        crypto.getRandomValues(bytes);
    } else {
        for (let i = 0; i < 16; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    }
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    return [...bytes].map((v, i) => `${i === 4 || i === 6 || i === 8 || i === 10 ? '-' : ''}${v.toString(16).padStart(2, '0')}`).join('');
}

// ===== tools/userscript/src/core/extract.js =====
// 三层抗改版正文提取引擎 + DOM 安全清洗 + Turndown Markdown 转换
// 依赖由构建脚本前置注入的 SITE_RULES_CONFIG、TurndownService、turndownPluginGfm

// 统一受保护内容标签集合：用于空节点判定、装饰分隔行排除、免责声明上浮保护与空链接/图注清理，
// 避免各清洗步骤对媒体、代码或嵌入元素的口径不一致导致误删。
const PROTECTED_CONTENT_TAGS = new Set([
    'IMG', 'VIDEO', 'AUDIO', 'SVG', 'IFRAME', 'TABLE', 'PRE', 'CODE', 'CANVAS', 'OBJECT', 'EMBED',
]);
const PROTECTED_CONTENT_SELECTOR = 'img, video, audio, svg, iframe, table, pre, code, canvas, object, embed';

function _hasProtectedContent(node) {
    if (!node || node.nodeType !== 1) return false;
    if (PROTECTED_CONTENT_TAGS.has(String(node.nodeName || '').toUpperCase())) return true;
    return Boolean(node.querySelector && node.querySelector(PROTECTED_CONTENT_SELECTOR));
}

function _hostMatchesSuffix(currentHost, suffix) {
    const h = String(currentHost || '').toLowerCase().split(':')[0];
    const s = String(suffix || '').toLowerCase().split(':')[0];
    return Boolean(h && s && (h === s || h.endsWith(`.${s}`)));
}

function findMatchingSiteRules(currentHost) {
    const sites = (SITE_RULES_CONFIG && Array.isArray(SITE_RULES_CONFIG.sites)) ? SITE_RULES_CONFIG.sites : [];
    return sites.filter((site) => (site.hosts || []).some((h) => _hostMatchesSuffix(currentHost, h)));
}

function _cleanTitleText(rawTitle, cutStr) {
    const text = String(rawTitle || '').replace(/\s+/g, ' ').trim();
    if (!text) return '';
    if (cutStr && text.includes(cutStr)) {
        const head = text.split(cutStr)[0].trim();
        if (head) return head;
    }
    return text;
}

function _extractDateIso(doc, dateSelectors) {
    const candidates = [];
    for (const sel of (dateSelectors || [])) {
        try {
            doc.querySelectorAll(sel).forEach((el) => {
                if (el && el.textContent && el.textContent.trim()) {
                    candidates.push(el.textContent.trim());
                }
            });
        } catch (_err) { /* ignore invalid selector */ }
    }
    const metaDate = doc.querySelector('meta[property="article:published_time"], meta[name="publishdate"], meta[name="pubdate"]');
    if (metaDate && metaDate.content) candidates.push(metaDate.content.trim());
    const timeEl = doc.querySelector('time[datetime]');
    if (timeEl && timeEl.getAttribute('datetime')) candidates.push(timeEl.getAttribute('datetime').trim());

    for (const raw of candidates) {
        const m = raw.match(/(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})/);
        if (m) {
            const y = m[1];
            const mo = m[2].padStart(2, '0');
            const d = m[3].padStart(2, '0');
            return `${y}-${mo}-${d}`;
        }
    }
    return '';
}

function findLargestTextBlock(doc) {
    const candidates = [...doc.querySelectorAll('article, main, section, div')];
    let bestEl = null;
    let bestScore = 0;
    for (const el of candidates) {
        if (el.id === 'myblog-userscript-host') continue;
        const tag = el.tagName.toLowerCase();
        const text = (el.textContent || '').replace(/\s+/g, ' ').trim();
        if (text.length < 80) continue;
        const pCount = el.querySelectorAll('p').length;
        const linkLen = [...el.querySelectorAll('a')].reduce((acc, a) => acc + (a.textContent || '').trim().length, 0);
        const linkRatio = linkLen / Math.max(text.length, 1);
        if (linkRatio > 0.65) continue;
        // 偏好 <article>/<main> 与段落丰富的叶级容器，抑制直接选中整个 wrapper
        const bonus = (tag === 'article' || tag === 'main') ? 1.35 : 1.0;
        const score = (text.length * (1 - linkRatio) + pCount * 40) * bonus / (1 + Math.max(0, el.querySelectorAll('article, main').length));
        if (score > bestScore) {
            bestScore = score;
            bestEl = el;
        }
    }
    return bestEl;
}

function resolveArticleTarget(options = {}) {
    const doc = options.doc || document;
    const currentHost = options.host || (typeof location !== 'undefined' ? location.host : '');
    const sourceUrl = options.sourceUrl || (typeof location !== 'undefined' ? location.href : 'https://example.invalid/');
    const customSelector = String(options.customSelector || '').trim();
    const useSelection = Boolean(options.useSelection);
    const forceFallback = Boolean(options.forceFallback);

    const siteMatches = findMatchingSiteRules(currentHost);
    const firstSite = siteMatches[0] || null;

    // 应急模式 1：用户选中文本
    if (useSelection && typeof window !== 'undefined' && window.getSelection) {
        const sel = window.getSelection();
        if (sel && sel.rangeCount > 0 && !sel.isCollapsed) {
            const frag = sel.getRangeAt(0).cloneContents();
            const box = doc.createElement('div');
            box.appendChild(frag);
            if ((box.textContent || '').trim().length > 0) {
                const rawTitle = _cleanTitleText(doc.title, firstSite?.variants?.[0]?.cutTitle || '');
                return {
                    title: rawTitle || '网页摘录文章',
                    element: box,
                    sourceUrl,
                    authoredOn: _extractDateIso(doc, []),
                    matchedRuleId: firstSite ? firstSite.id : 'selection',
                    matchedVariant: '当前鼠标选中文本',
                    matchedSelector: ':selection',
                    siteRule: firstSite,
                };
            }
        }
        throw new Error('当前未选中任何网页文字，请先在原页面拖选正文后再点「用当前选中文本」。');
    }

    // 应急模式 2：临时 CSS 选择器覆盖
    if (customSelector) {
        let el = null;
        try {
            el = doc.querySelector(customSelector);
        } catch (_err) {
            throw new Error(`CSS 选择器语法无效：${customSelector}`);
        }
        if (!el) throw new Error(`当前页面未找到匹配选择器「${customSelector}」的元素。`);
        const v0 = firstSite?.variants?.[0] || {};
        const titleEl = (v0.titleSelectors || ['h1']).map((s) => doc.querySelector(s)).find(Boolean);
        const title = _cleanTitleText(titleEl?.textContent || doc.title, v0.cutTitle || '');
        return {
            title: title || '未命名网页文章',
            element: el,
            sourceUrl,
            authoredOn: _extractDateIso(doc, v0.dateSelectors || []),
            matchedRuleId: firstSite ? firstSite.id : 'custom_selector',
            matchedVariant: '临时选择器热修',
            matchedSelector: customSelector,
            siteRule: firstSite,
        };
    }

    // 第 1 层：声明式站点规则 + 多版式套件成套联动探测
    if (!forceFallback && siteMatches.length > 0) {
        const candidateVariants = [];
        for (const site of siteMatches) {
            for (const v of (site.variants || [])) {
                candidateVariants.push({ site, variant: v });
            }
        }
        // 第一轮：严格有效正文检测（> 20 字）
        for (const { site, variant } of candidateVariants) {
            for (const sel of (variant.contentSelectors || [])) {
                const el = doc.querySelector(sel);
                if (!el) continue;
                if ((el.textContent || '').trim().length > 20) {
                    const titleEl = (variant.titleSelectors || ['h1']).map((s) => doc.querySelector(s)).find(Boolean);
                    const title = _cleanTitleText(titleEl?.textContent || doc.title, variant.cutTitle || '');
                    return {
                        title: title || _cleanTitleText(doc.title, '') || '未命名网页文章',
                        element: el,
                        sourceUrl,
                        authoredOn: _extractDateIso(doc, variant.dateSelectors || []),
                        matchedRuleId: site.id,
                        matchedVariant: variant.name || site.name,
                        matchedSelector: sel,
                        siteRule: site,
                    };
                }
            }
        }
        // 第二轮：宽松节点命中
        for (const { site, variant } of candidateVariants) {
            for (const sel of (variant.contentSelectors || [])) {
                const el = doc.querySelector(sel);
                if (el) {
                    const titleEl = (variant.titleSelectors || ['h1']).map((s) => doc.querySelector(s)).find(Boolean);
                    const title = _cleanTitleText(titleEl?.textContent || doc.title, variant.cutTitle || '');
                    return {
                        title: title || _cleanTitleText(doc.title, '') || '未命名网页文章',
                        element: el,
                        sourceUrl,
                        authoredOn: _extractDateIso(doc, variant.dateSelectors || []),
                        matchedRuleId: site.id,
                        matchedVariant: `${variant.name || site.name}（弱命中）`,
                        matchedSelector: sel,
                        siteRule: site,
                    };
                }
            }
        }
    }

    // 第 2 层：最大文本块启发式兜底
    const fallbackEl = findLargestTextBlock(doc);
    if (!fallbackEl) {
        throw new Error('未找到正文容器，请点击右上角「调整抓取」手动输入 CSS 选择器或拖选文本。');
    }
    const h1 = doc.querySelector('h1');
    const fallbackTitle = _cleanTitleText(h1?.textContent || doc.title, '');
    return {
        title: fallbackTitle || '未命名网页文章',
        element: fallbackEl,
        sourceUrl,
        authoredOn: _extractDateIso(doc, []),
        matchedRuleId: firstSite ? firstSite.id : 'heuristic',
        matchedVariant: '最大文本块启发式兜底',
        matchedSelector: fallbackEl.id ? `#${fallbackEl.id}` : fallbackEl.tagName.toLowerCase(),
        siteRule: firstSite,
    };
}

function _guessImageExtFromUrl(urlStr) {
    try {
        const u = new URL(urlStr);
        const m = u.pathname.toLowerCase().match(/\.(png|jpe?g|gif|webp|bmp|avif)(?:$|\?)/);
        if (m) return m[1] === 'jpeg' ? 'jpg' : m[1];
        const fmt = (u.searchParams.get('wx_fmt') || u.searchParams.get('format') || '').toLowerCase();
        if (['png', 'jpg', 'jpeg', 'gif', 'webp'].includes(fmt)) return fmt === 'jpeg' ? 'jpg' : fmt;
    } catch (_err) { /* ignore */ }
    return 'png';
}

function _extractImageUrl(imgNode, imageAttrs, sourceUrl) {
    for (const attr of imageAttrs) {
        const val = imgNode.getAttribute(attr);
        if (val && val.trim()) {
            const trimmed = val.trim();
            if (trimmed.startsWith('data:image/svg+xml')) continue;
            try {
                const abs = new URL(trimmed, sourceUrl).href;
                if (abs.startsWith('http://') || abs.startsWith('https://')) return abs;
            } catch (_err) { /* continue */ }
        }
    }
    const srcset = imgNode.getAttribute('srcset');
    if (srcset) {
        const first = srcset.split(',')[0].trim().split(/\s+/)[0];
        if (first) {
            try {
                const abs = new URL(first, sourceUrl).href;
                if (abs.startsWith('http://') || abs.startsWith('https://')) return abs;
            } catch (_err) { /* ignore */ }
        }
    }
    return '';
}

function _sanitizeComplexHtmlTable(tableNode) {
    // 保留合法表格标签与合并单元格属性，彻底清除宿主脚本、事件属性与内联 style
    const allowedTags = new Set(['TABLE', 'THEAD', 'TBODY', 'TFOOT', 'TR', 'TH', 'TD', 'CAPTION']);
    const allowedAttrs = {
        TH: new Set(['rowspan', 'colspan', 'align', 'scope']),
        TD: new Set(['rowspan', 'colspan', 'align']),
    };
    const clone = tableNode.cloneNode(true);
    // 先清理根 <table> 自身的所有非白名单属性（如 onclick/style/class）
    for (const attr of [...clone.attributes]) {
        clone.removeAttribute(attr.name);
    }
    const walk = (node) => {
        const children = [...node.childNodes];
        for (const child of children) {
            if (child.nodeType === 1) {
                const tag = child.tagName.toUpperCase();
                if (!allowedTags.has(tag)) {
                    // 将单元格内非表格装饰标签压平保留文本与换行
                    if (tag === 'BR') continue;
                    if (tag === 'CODE') {
                        const txt = child.ownerDocument.createTextNode(`\`${child.textContent || ''}\``);
                        child.replaceWith(txt);
                        continue;
                    }
                    walk(child);
                    while (child.firstChild) node.insertBefore(child.firstChild, child);
                    child.remove();
                    continue;
                }
                const keepSet = allowedAttrs[tag] || new Set();
                for (const attr of [...child.attributes]) {
                    if (!keepSet.has(attr.name.toLowerCase())) {
                        child.removeAttribute(attr.name);
                    }
                }
                walk(child);
            }
        }
    };
    walk(clone);
    return clone.outerHTML.replace(/\s*\n\s*/g, '');
}

function _isComplexTable(tableNode) {
    if (!tableNode || tableNode.nodeName !== 'TABLE') return false;
    if (tableNode.querySelector('[rowspan], [colspan]')) return true;
    const firstRow = tableNode.rows && tableNode.rows[0];
    if (!firstRow) return true;
    const hasHeader = firstRow.parentNode?.nodeName === 'THEAD'
        || [...firstRow.cells].every((c) => c.nodeName === 'TH');
    return !hasHeader;
}

function _recoverMathExpressions(clone) {
    const doc = clone.ownerDocument;
    const makePlaceholder = (tex, isBlock) => {
        const el = doc.createElement(isBlock ? 'div' : 'span');
        el.setAttribute(isBlock ? 'data-mb-math-block' : 'data-mb-math-inline', tex);
        // Turndown 会跳过空内容元素，写入文本确保必定命中 myblogMathInline / myblogMathBlock 规则
        el.textContent = tex;
        return el;
    };
    // 1. 知乎公式节点 span.ztext-math[data-tex] / img[eeimg][alt]
    clone.querySelectorAll('span.ztext-math[data-tex]').forEach((node) => {
        const tex = (node.getAttribute('data-tex') || '').trim();
        if (!tex) return;
        const isBlock = node.classList.contains('ztext-math-block') || node.parentElement?.classList?.contains('ztext-math-block');
        node.replaceWith(makePlaceholder(tex, isBlock));
    });
    clone.querySelectorAll('img[eeimg][alt]').forEach((node) => {
        const tex = (node.getAttribute('alt') || '').trim();
        if (!tex) return;
        const isBlock = node.getAttribute('eeimg') === '2';
        node.replaceWith(makePlaceholder(tex, isBlock));
    });
    // 2. KaTeX / MathJax annotation[encoding="application/x-tex"]
    clone.querySelectorAll('.katex-display, .katex, mjx-container').forEach((node) => {
        const ann = node.querySelector('annotation[encoding="application/x-tex"]');
        if (!ann || !ann.textContent) return;
        const tex = ann.textContent.trim();
        if (!tex) return;
        const isBlock = node.classList.contains('katex-display') || node.getAttribute('display') === 'true';
        node.replaceWith(makePlaceholder(tex, isBlock));
    });
}

function _trimFooterByPatterns(clone, patterns, options = {}) {
    if (!Array.isArray(patterns) || !patterns.length) return 0;
    const trimSignatureDividers = Boolean(options && options.trimSignatureDividers);
    const regexes = [];
    for (const raw of patterns) {
        if (typeof raw !== 'string' || !raw.trim()) continue;
        try {
            regexes.push(new RegExp(raw, 'i'));
        } catch (_err) { /* ignore invalid rule pattern */ }
    }
    if (!regexes.length) return 0;

    const norm = (node) => {
        if (!node) return '';
        const raw = node.nodeType === 3 ? node.nodeValue : node.textContent;
        return String(raw || '').replace(/[\u200B\uFEFF]+/g, '').replace(/\s+/g, ' ').trim();
    };
    const isEmptyNode = (node) => {
        if (!node) return true;
        if (node.nodeType === 3) return !norm(node);
        if (node.nodeType !== 1) return true;
        const tag = String(node.nodeName || '').toUpperCase();
        if (tag === 'HR') return false;
        if (_hasProtectedContent(node)) return false;
        if (node.querySelector && node.querySelector('hr')) return false;
        return !norm(node);
    };
    const isDividerNode = (node) => {
        if (!node || node.nodeType !== 1) return false;
        const tag = String(node.nodeName || '').toUpperCase();
        if (tag === 'HR') return true;
        if (_hasProtectedContent(node)) return false;
        const t = norm(node);
        if (!t) {
            return Boolean(node.querySelector && node.querySelector('hr'));
        }
        const compact = t.replace(/[\s\u200B\uFEFF]+/g, '');
        return /^([-—─_=*·])\1{2,}$/u.test(compact);
    };
    const hasProtectedNodeOutside = (container, excludedSubtree) => {
        const walk = (node) => {
            for (const child of (node.childNodes || [])) {
                if (child === excludedSubtree) continue;
                if (child.nodeType !== 1) continue;
                if (PROTECTED_CONTENT_TAGS.has(String(child.nodeName || '').toUpperCase())) {
                    return true;
                }
                if (walk(child)) return true;
            }
            return false;
        };
        return walk(container);
    };

    // 仅识别独立短署名行（文 /、作者：、记者：、编辑：、责任编辑：、排版：、版式：、审核：、终审：、总监：等），
    // 避免误跨正文短句、标题或媒体容器。
    const SIGNATURE_LINE_RE = /^(?:(?:文\s*[/／]\s*图|图\s*[/／]\s*文|文|图)\s*[:：/／|｜]|(?:文字|图片|摄影|摄像|视频|采写|撰文|撰稿|作者|记者|通讯员|编辑|责编|责任编辑|执行编辑|值班编辑|美编|排版|版式|校对|审校|审核|初审|复审|终审|编审|总监|监制|签发|统筹|策划|来源|供稿)\s*(?:[:：/／|｜]|\s+))\S/u;
    const stripOuterParens = (text) => text.replace(/^[（(]\s*/, '').replace(/\s*[）)]$/, '').trim();
    const extractLogicalLines = (node) => {
        const lines = [''];
        const walk = (cur) => {
            if (!cur) return;
            if (cur.nodeType === 3) {
                lines[lines.length - 1] += String(cur.nodeValue || '');
                return;
            }
            if (cur.nodeType !== 1) return;
            if (String(cur.nodeName || '').toUpperCase() === 'BR') {
                lines.push('');
                return;
            }
            for (const child of (cur.childNodes || [])) {
                walk(child);
            }
        };
        walk(node);
        return lines
            .map((line) => line.replace(/[\u200B\uFEFF]+/g, '').replace(/\s+/g, ' ').trim())
            .filter(Boolean);
    };
    const isSignatureNode = (node) => {
        if (!node || (node.nodeType !== 1 && node.nodeType !== 3)) return false;
        if (node.nodeType === 1) {
            const tag = String(node.nodeName || '').toUpperCase();
            if (/^H[1-6]$/.test(tag)) return false;
            if (_hasProtectedContent(node)) return false;
        }
        const lines = node.nodeType === 3 ? [norm(node)].filter(Boolean) : extractLogicalLines(node);
        if (!lines.length || lines.length > 6) return false;
        return lines.every((line) => {
            if (line.length > 60 || /[。！？；]/.test(line)) return false;
            return SIGNATURE_LINE_RE.test(stripOuterParens(line));
        });
    };

    const DESCEND_CONTAINER_TAGS = new Set(['SECTION', 'DIV', 'ARTICLE', 'MAIN']);
    const WRAPPER_CONTAINER_TAGS = new Set(['SECTION', 'DIV']);
    const BLOCK_CHILD_SELECTOR = 'p, div, section, article, main, hr, h1, h2, h3, h4, h5, h6, ul, ol, blockquote, table, pre, figure';
    const shouldDescendContainer = (node) => {
        if (!node || node.nodeType !== 1) return false;
        const tag = String(node.nodeName || '').toUpperCase();
        if (!DESCEND_CONTAINER_TAGS.has(tag)) return false;
        if (isEmptyNode(node) || isDividerNode(node)) return false;
        return Boolean(node.querySelector && node.querySelector(BLOCK_CHILD_SELECTOR));
    };
    const findPrevCandidate = (fromNode, root) => {
        let cur = fromNode;
        while (cur && cur !== root) {
            let prev = cur.previousSibling;
            while (prev) {
                if (prev.nodeType === 3 && !norm(prev)) {
                    prev = prev.previousSibling;
                    continue;
                }
                if (prev.nodeType !== 1 && prev.nodeType !== 3) {
                    prev = prev.previousSibling;
                    continue;
                }
                if (prev.nodeType === 1 && shouldDescendContainer(prev)) {
                    cur = prev;
                    prev = cur.lastChild;
                    continue;
                }
                return prev;
            }
            cur = cur.parentNode;
        }
        return null;
    };

    // 从文末向前查找命中的短声明节点，避免误伤包裹整篇文章的大容器
    const allEls = [...clone.querySelectorAll('*')];
    let hit = null;
    for (let i = allEls.length - 1; i >= 0; i -= 1) {
        const el = allEls[i];
        const txt = norm(el);
        if (!txt || txt.length > 120) continue;
        if (regexes.some((re) => re.test(txt))) {
            hit = el;
            break;
        }
    }
    if (!hit) return 0;

    // 仅当父容器文本与命中节点严格一致且不包含 cutoff 之外的媒体/代码块时才上浮，
    // 防止短容器上浮误吞前置图片、表格或结语段落。
    const hitText = norm(hit);
    let cutoff = hit;
    while (cutoff.parentNode && cutoff.parentNode !== clone) {
        const p = cutoff.parentNode;
        if (p.nodeType !== 1) break;
        if (norm(p) !== hitText) break;
        if (hasProtectedNodeOutside(p, cutoff)) break;
        cutoff = p;
    }

    // 文末位置守卫：统计 cutoff 之后（含祖先层后续兄弟）的可见纯文本总量。
    // 若命中位置后仍跟着大量正文（> 200 字，或 > 80 字且占全文 > 20%），
    // 视为正文中段引用了该声明，直接放弃裁剪以避免误截后半篇。
    const totalTextLen = norm(clone).length;
    let afterTextLen = 0;
    let anc = cutoff;
    while (anc && anc !== clone) {
        let sib = anc.nextSibling;
        while (sib) {
            afterTextLen += norm(sib).length;
            sib = sib.nextSibling;
        }
        anc = anc.parentNode;
    }
    if (afterTextLen > 200 || (afterTextLen > 80 && afterTextLen / Math.max(totalTextLen, 1) > 0.2)) {
        return 0;
    }

    let removed = 0;
    const touchedParents = new Set();

    if (trimSignatureDividers) {
        // 仅在站点显式启用且文末免责声明已定位时，从 cutoff 向前做有界扫描（最多 12 个节点）：
        // 跨过独立短署名行，清理署名区前后/之间的纯装饰分隔行与紧邻冗余空白节点，绝对保留署名行与正文。
        const MAX_SIGNATURE_SCAN_STEPS = 12;
        const pendingEmpty = [];
        let justRemovedDivider = false;
        let steps = 0;
        let candidate = findPrevCandidate(cutoff, clone);
        while (candidate && steps < MAX_SIGNATURE_SCAN_STEPS) {
            steps += 1;
            const nextCandidate = findPrevCandidate(candidate, clone);
            if (isDividerNode(candidate)) {
                if (candidate.parentNode && candidate.parentNode !== clone) {
                    touchedParents.add(candidate.parentNode);
                }
                candidate.remove();
                removed += 1;
                for (const emp of pendingEmpty) {
                    if (emp.parentNode && emp.parentNode !== clone) {
                        touchedParents.add(emp.parentNode);
                    }
                    emp.remove();
                    removed += 1;
                }
                pendingEmpty.length = 0;
                justRemovedDivider = true;
                candidate = nextCandidate;
                continue;
            }
            if (isEmptyNode(candidate)) {
                if (justRemovedDivider) {
                    if (candidate.parentNode && candidate.parentNode !== clone) {
                        touchedParents.add(candidate.parentNode);
                    }
                    candidate.remove();
                    removed += 1;
                } else {
                    pendingEmpty.push(candidate);
                }
                candidate = nextCandidate;
                continue;
            }
            if (isSignatureNode(candidate)) {
                // 保留署名行本身，不删除署名行与非分隔行之间的空白
                pendingEmpty.length = 0;
                justRemovedDivider = false;
                candidate = nextCandidate;
                continue;
            }
            break;
        }
    } else {
        // 默认保守模式：若声明紧邻前置分割线（<hr> 或纯装饰分隔行，中间仅隔空段落），一并移除
        const pendingEmpty = [];
        let prev = cutoff.previousSibling;
        while (prev) {
            if (isDividerNode(prev)) {
                const dividerToRemove = prev;
                prev = prev.previousSibling;
                dividerToRemove.remove();
                removed += 1;
                for (const emp of pendingEmpty) {
                    emp.remove();
                    removed += 1;
                }
                break;
            }
            if (isEmptyNode(prev)) {
                pendingEmpty.push(prev);
                prev = prev.previousSibling;
                continue;
            }
            break;
        }
    }

    if (trimSignatureDividers && cutoff.parentNode && cutoff.parentNode !== clone) {
        touchedParents.add(cutoff.parentNode);
    }

    // 删除声明块及其后全部兄弟节点（如公众号版权图、引导关注 GIF、隐藏样式节点等）
    let cur = cutoff;
    while (cur) {
        const next = cur.nextSibling;
        cur.remove();
        removed += 1;
        cur = next;
    }

    // 仅清理因移除分隔行或尾部声明而变成空的无内容包装容器，绝不删除含正文的父容器
    for (const parent of touchedParents) {
        let p = parent;
        while (p && p !== clone && p.parentNode && p.nodeType === 1) {
            const tag = String(p.nodeName || '').toUpperCase();
            if (!WRAPPER_CONTAINER_TAGS.has(tag)) break;
            if (!isEmptyNode(p)) break;
            const nextP = p.parentNode;
            p.remove();
            p = nextP;
        }
    }
    return removed;
}

function _removeImageAndCleanAncestors(imgNode, root) {
    const normText = (node) => {
        if (!node) return '';
        const raw = node.nodeType === 3 ? node.nodeValue : node.textContent;
        return String(raw || '').replace(/\s+/g, ' ').trim();
    };
    const hasNonFigcaptionContent = (node) => {
        for (const child of (node.childNodes || [])) {
            if (child.nodeType === 3) {
                if (String(child.nodeValue || '').trim()) return true;
            } else if (child.nodeType === 1) {
                const tag = String(child.nodeName || '').toUpperCase();
                if (tag === 'FIGCAPTION') continue;
                if (PROTECTED_CONTENT_TAGS.has(tag)) return true;
                if (hasNonFigcaptionContent(child)) return true;
            }
        }
        return false;
    };

    const startParent = imgNode.parentNode;
    imgNode.remove();

    // 沿父级链清理因去图产生的空 <a>（防止 Turndown 输出 [](url)）与仅剩 <figcaption> 的孤立 <figure>
    let cur = startParent;
    while (cur && cur !== root && cur.nodeType === 1) {
        const parent = cur.parentNode;
        const tag = String(cur.nodeName || '').toUpperCase();
        if (tag === 'A') {
            const hasProtectedContent = Boolean(cur.querySelector && cur.querySelector(PROTECTED_CONTENT_SELECTOR));
            if (!normText(cur) && !hasProtectedContent) {
                cur.remove();
            }
        } else if (tag === 'FIGURE') {
            if (!hasNonFigcaptionContent(cur)) {
                cur.remove();
            }
        }
        cur = parent;
    }
}

function convertTargetToMarkdown(articleTarget, options = {}) {
    const importRemoteImages = options.importRemoteImages !== false;
    const stripImages = options.stripImages === true;
    const maxImages = Number(options.maxImages || 50);
    const siteRule = articleTarget.siteRule || null;
    const imageAttrs = [
        ...(siteRule?.imageAttrs || []),
        ...(SITE_RULES_CONFIG?.default_image_attrs || ['data-original', 'data-actualsrc', 'data-src', 'data-lazy-src', 'src']),
    ];
    const removeSelectors = [
        ...(SITE_RULES_CONFIG?.default_remove_selectors || ['script', 'style', 'noscript', 'iframe', 'nav', 'footer', 'aside']),
        ...(siteRule?.removeSelectors || []),
    ];

    // 严格克隆清洗，绝不修改宿主网页原始 DOM
    const clone = articleTarget.element.cloneNode(true);
    for (const sel of removeSelectors) {
        try {
            clone.querySelectorAll(sel).forEach((n) => n.remove());
        } catch (_err) { /* ignore */ }
    }
    clone.querySelectorAll('picture source').forEach((s) => s.remove());

    // 裁剪站点规则声明的尾部版权/免责声明及其下方全部冗余图片与节点（用户手动划选文本时跳过自动裁剪）
    if (articleTarget.matchedSelector !== ':selection') {
        _trimFooterByPatterns(clone, siteRule?.cutoffFooterPatterns || [], {
            trimSignatureDividers: Boolean(siteRule?.trimSignatureDividers),
        });
    }

    // 公式提前还原为 TeX 文本，避免 Turndown 拆成乱码
    _recoverMathExpressions(clone);

    // 拆解人民网/政府网常见的单列图片排版布局表（如 table.pci_c），避免图片被当作复杂数据表剥离
    clone.querySelectorAll('table').forEach((tbl) => {
        if (!tbl.querySelector('img')) return;
        const hasComplexSpan = Boolean(tbl.querySelector('[rowspan], [colspan]'));
        const hasThead = Boolean(tbl.querySelector('thead, th'));
        const maxCols = Math.max(0, ...[...tbl.rows].map((r) => r.cells.length));
        if (tbl.classList.contains('pci_c') || (!hasComplexSpan && !hasThead && maxCols <= 1)) {
            const frag = clone.ownerDocument.createDocumentFragment();
            [...tbl.querySelectorAll('td')].forEach((td) => {
                const p = clone.ownerDocument.createElement('p');
                while (td.firstChild) p.appendChild(td.firstChild);
                frag.appendChild(p);
            });
            tbl.replaceWith(frag);
        }
    });

    // 扫描并标记图片（本地化转存上限 maxImages 张，超出部分优雅保留外链）
    const imageItems = [];
    const urlToKey = new Map();
    let overflowImages = 0;

    clone.querySelectorAll('img').forEach((img) => {
        const w = Number(img.getAttribute('width') || 0);
        const h = Number(img.getAttribute('height') || 0);
        if ((w === 1 && h === 1) || img.getAttribute('aria-hidden') === 'true') {
            _removeImageAndCleanAncestors(img, clone);
            return;
        }
        const absUrl = _extractImageUrl(img, imageAttrs, articleTarget.sourceUrl);
        if (!absUrl) {
            _removeImageAndCleanAncestors(img, clone);
            return;
        }
        if (importRemoteImages) {
            let assetKey = urlToKey.get(absUrl);
            if (!assetKey) {
                if (imageItems.length < maxImages) {
                    const ext = _guessImageExtFromUrl(absUrl);
                    assetKey = `images/web-${String(imageItems.length + 1).padStart(3, '0')}.${ext}`;
                    urlToKey.set(absUrl, assetKey);
                    imageItems.push({
                        asset_key: assetKey,
                        remote_url: absUrl,
                        filename: assetKey.split('/').pop(),
                        ext,
                    });
                } else {
                    overflowImages += 1;
                }
            }
            if (assetKey) {
                img.setAttribute('data-mb-target', assetKey);
                img.setAttribute('data-mb-remote', absUrl);
            } else {
                img.setAttribute('data-mb-target', absUrl);
            }
        } else if (stripImages) {
            // 未勾选「抓图转存到博客媒体库」且明确去图时，移除图片并清理空 <a> 与孤立 <figure>
            _removeImageAndCleanAncestors(img, clone);
            return;
        } else {
            // 不抓图转存但保留图片（如勾选抓图时的本地「下载 .md」）：保留原图片外链地址
            img.setAttribute('data-mb-target', absUrl);
        }
        img.removeAttribute('src');
        img.removeAttribute('srcset');
    });

    const service = new TurndownService({ headingStyle: 'atx', codeBlockStyle: 'fenced' });
    service.use(turndownPluginGfm.gfm);
    service.remove(['style', 'script', 'noscript']);

    // 数学公式直出规则：绕过 Turndown 文本转义，杜绝 \log / x_1 被二次转义成 \\log / x\_1
    service.addRule('myblogMathInline', {
        filter: (node) => node.nodeType === 1 && node.hasAttribute('data-mb-math-inline'),
        replacement: (_content, node) => `$${node.getAttribute('data-mb-math-inline') || ''}$`,
    });
    service.addRule('myblogMathBlock', {
        filter: (node) => node.nodeType === 1 && node.hasAttribute('data-mb-math-block'),
        replacement: (_content, node) => `\n\n$$\n${node.getAttribute('data-mb-math-block') || ''}\n$$\n\n`,
    });

    // 增强代码块语言识别（兼容 data-lang / language-xxx / lang-xxx）
    service.addRule('myblogFencedCode', {
        filter: (node) => node.nodeName === 'PRE' && node.querySelector('code'),
        replacement: (_content, node, opts) => {
            const codeEl = node.querySelector('code');
            const cls = `${node.className || ''} ${codeEl.className || ''}`;
            const m = cls.match(/(?:language-|lang-)([a-zA-Z0-9_+#-]+)/);
            const lang = (codeEl.getAttribute('data-lang') || node.getAttribute('data-lang') || (m ? m[1] : '') || '').toLowerCase();
            const rawCode = (codeEl.textContent || '').replace(/\r\n/g, '\n').replace(/\n$/, '');
            const fence = opts.fence || '```';
            return `\n\n${fence}${lang}\n${rawCode}\n${fence}\n\n`;
        },
    });

    // 复杂跨行/跨列或无表头表格保留清理后的原生 HTML <table>（myblog MarkdownBlock 原生渲染）
    service.addRule('myblogComplexTable', {
        filter: (node) => _isComplexTable(node),
        replacement: (_content, node) => `\n\n${_sanitizeComplexHtmlTable(node)}\n\n`,
    });

    // 图片规则：输出 asset_key 相对路径或外链，并保留 alt 与 title
    service.addRule('myblogImportImage', {
        filter: 'img',
        replacement: (_content, node) => {
            const target = node.getAttribute('data-mb-target') || '';
            if (!target) return '';
            const alt = String(node.getAttribute('alt') || '').replace(/[\r\n]+/g, ' ').replace(/[\[\]]/g, '\\$&').trim();
            const title = String(node.getAttribute('title') || '').replace(/[\r\n]+/g, ' ').replace(/"/g, '\\"').trim();
            return `![${alt}](${target}${title ? ` "${title}"` : ''})`;
        },
    });

    const bodyMd = service.turndown(clone).trim();
    if (!bodyMd) throw new Error('正文转换结果为空，请尝试「调整抓取」切换选择器。');

    const markdown = bodyMd;
    const firstPara = [...clone.querySelectorAll('p')].map((p) => (p.textContent || '').replace(/\s+/g, ' ').trim()).find((t) => t.length >= 15) || '';
    const metaDesc = (articleTarget.element.ownerDocument?.querySelector('meta[name="description"]')?.content || '').trim();
    const introGuess = String(metaDesc || firstPara || '').slice(0, 300);

    return {
        markdown,
        introGuess,
        images: imageItems,
        overflowImages,
        charCount: bodyMd.length,
    };
}

function revertFailedImagesInMarkdown(markdown, failedImageMap) {
    // 当单张防盗链图下载失败或超过单图大小上限时，把相对占位键安全回退为原始外链，不阻断整篇导入
    let out = String(markdown || '');
    for (const [assetKey, remoteUrl] of Object.entries(failedImageMap || {})) {
        if (!assetKey || !remoteUrl) continue;
        out = out.split(`](${assetKey})`).join(`](${remoteUrl})`);
        out = out.split(`](${assetKey} `).join(`](${remoteUrl} `);
    }
    return out;
}

function buildDiagnosticReport(articleTarget, doc = document) {
    const currentHost = typeof location !== 'undefined' ? location.host : '';
    const currentPath = typeof location !== 'undefined' ? location.pathname : '';
    const matchedSites = findMatchingSiteRules(currentHost);
    const selectorCounts = {};
    for (const s of matchedSites) {
        for (const v of (s.variants || [])) {
            for (const sel of (v.contentSelectors || [])) {
                try {
                    const el = doc.querySelector(sel);
                    selectorCounts[sel] = el ? (el.textContent || '').trim().length : 0;
                } catch (_err) {
                    selectorCounts[sel] = -1;
                }
            }
        }
    }
    const topContainers = [...doc.querySelectorAll('article, main, section, div')]
        .filter((el) => el.id !== 'myblog-userscript-host')
        .map((el) => ({
            tag: el.tagName.toLowerCase(),
            id: el.id || '',
            className: String(el.className || '').trim().slice(0, 80),
            textLength: (el.textContent || '').replace(/\s+/g, ' ').trim().length,
            imgCount: el.querySelectorAll('img').length,
        }))
        .filter((item) => item.textLength > 100)
        .sort((a, b) => b.textLength - a.textLength)
        .slice(0, 5);

    const imgAttrStats = {};
    if (articleTarget?.element) {
        const attrs = ['src', 'data-src', 'data-original', 'data-actualsrc', 'data-lazy-src', 'srcset'];
        for (const a of attrs) imgAttrStats[a] = 0;
        articleTarget.element.querySelectorAll('img').forEach((img) => {
            for (const a of attrs) {
                if (img.getAttribute(a)) imgAttrStats[a] += 1;
            }
        });
    }

    return {
        script_version: SITE_RULES_CONFIG?.version || '1.0.0',
        host: currentHost,
        path_prefix: currentPath.split('/').slice(0, 3).join('/'),
        matched_rule_id: articleTarget?.matchedRuleId || null,
        matched_variant: articleTarget?.matchedVariant || null,
        matched_selector: articleTarget?.matchedSelector || null,
        extracted_text_length: articleTarget?.element ? (articleTarget.element.textContent || '').trim().length : 0,
        selector_text_lengths: selectorCounts,
        top_containers: topContainers,
        image_attr_stats: imgAttrStats,
    };
}

// ===== tools/userscript/src/core/api.js =====
// myblog /api/markdown-import/ 全链路 GM_xmlhttpRequest 客户端
// 安全边界：Authorization: Bearer 仅发送给经校验的 siteUrl origin，绝不发给第三方抓图域名。

function normalizeSiteOrigin(rawUrl) {
    const text = String(rawUrl || '').trim().replace(/\/+$/, '');
    if (!text) throw new Error('站点地址不能为空');
    const url = new URL(/^[a-z][a-z\d+.-]*:\/\//i.test(text) ? text : `https://${text}`);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) {
        throw new Error('站点地址只支持 http:// 或 https://，不能包含用户名密码');
    }
    return url.origin;
}

function gmHttpRequest({ url, method = 'GET', headers = {}, data = undefined, responseType = 'text', timeout = 30000 }) {
    const xhrFn = typeof GM_xmlhttpRequest === 'function'
        ? GM_xmlhttpRequest
        : (typeof GM !== 'undefined' && typeof GM.xmlHttpRequest === 'function' ? GM.xmlHttpRequest.bind(GM) : null);
    if (!xhrFn) {
        return Promise.reject(new Error('当前环境缺少 GM_xmlhttpRequest（请通过 AdGuard、Tampermonkey 或脚本猫运行）'));
    }
    return new Promise((resolve, reject) => {
        const opts = {
            method,
            url,
            headers,
            data,
            timeout,
            anonymous: true,
            withCredentials: false,
            onload: (res) => resolve(res),
            onerror: (res) => {
                // AdGuard 等管理器在 HTTP 4xx/5xx 时可能走 onerror 而非 onload，若带有效状态码则交回上层解析真实业务报错
                if (res && typeof res.status === 'number' && res.status > 0) {
                    return resolve(res);
                }
                reject(new Error('网络请求失败，请检查博客地址与网络连通性'));
            },
            ontimeout: () => reject(new Error('网络请求超时，请稍后重试')),
        };
        if (responseType && responseType !== 'text') {
            opts.responseType = responseType;
        }
        xhrFn(opts);
    });
}

function _uint8ToBase64(uint8) {
    const chunkSize = 0x8000;
    const parts = [];
    for (let i = 0; i < uint8.length; i += chunkSize) {
        parts.push(String.fromCharCode.apply(null, uint8.subarray(i, i + chunkSize)));
    }
    return btoa(parts.join(''));
}

function _detectImageExtFromBytes(uint8, contentType, fallbackExt) {
    if (uint8.length >= 8 && uint8[0] === 0x89 && uint8[1] === 0x50 && uint8[2] === 0x4e && uint8[3] === 0x47) return 'png';
    if (uint8.length >= 3 && uint8[0] === 0xff && uint8[1] === 0xd8 && uint8[2] === 0xff) return 'jpg';
    if (uint8.length >= 6 && uint8[0] === 0x47 && uint8[1] === 0x49 && uint8[2] === 0x46) return 'gif';
    if (uint8.length >= 12 && uint8[0] === 0x52 && uint8[1] === 0x49 && uint8[8] === 0x57 && uint8[9] === 0x45) return 'webp';
    const ct = String(contentType || '').toLowerCase();
    if (ct.includes('png')) return 'png';
    if (ct.includes('jpeg') || ct.includes('jpg')) return 'jpg';
    if (ct.includes('webp')) return 'webp';
    if (ct.includes('gif')) return 'gif';
    return fallbackExt || 'png';
}

function _mimeForExt(ext) {
    const map = { png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', webp: 'image/webp', gif: 'image/gif', bmp: 'image/bmp', avif: 'image/avif' };
    return map[String(ext || '').toLowerCase()] || 'application/octet-stream';
}

class MyblogImportApiClient {
    constructor(siteUrl, token = '') {
        this.origin = normalizeSiteOrigin(siteUrl);
        this.token = String(token || '').trim();
    }

    _endpoint(path) {
        const clean = String(path || '').replace(/^\/+/, '');
        const full = new URL(`/api/markdown-import/${clean}`, `${this.origin}/`);
        if (full.origin !== this.origin) throw new Error('目标接口发生跨域偏移，已拦截');
        return full.href;
    }

    async _requestJson(path, { method = 'GET', jsonBody = null, formData = null, extraHeaders = {}, requireAuth = true, timeout = 30000 } = {}) {
        const headers = { Accept: 'application/json', ...extraHeaders };
        if (requireAuth) {
            if (!this.token) throw new Error('尚未连接站点或缺少导入令牌');
            headers.Authorization = `Bearer ${this.token}`;
        }
        let data;
        if (formData) {
            data = formData;
        } else if (jsonBody !== null && jsonBody !== undefined) {
            headers['Content-Type'] = 'application/json';
            data = JSON.stringify(jsonBody);
        }
        const res = await gmHttpRequest({ url: this._endpoint(path), method, headers, data, timeout });
        let payload = null;
        try {
            payload = JSON.parse(res.responseText || '{}');
        } catch (_err) {
            const snippet = String(res.responseText || '').replace(/\s+/g, ' ').trim().slice(0, 90);
            throw new Error(`接口返回非 JSON 响应（HTTP ${res.status}${snippet ? `: ${snippet}` : ''}）`);
        }
        if (res.status < 200 || res.status >= 300) {
            const code = payload?.code || `http_${res.status}`;
            const msg = payload?.message || `请求失败（HTTP ${res.status}）`;
            const err = new Error(`[${res.status} ${code}] ${msg}`);
            err.status = res.status;
            err.code = code;
            throw err;
        }
        return payload;
    }

    async exchangePairCode(pairCode, clientName = '浏览器油猴导入助手') {
        const res = await this._requestJson('pair/exchange/', {
            method: 'POST',
            jsonBody: { pair_code: String(pairCode || '').trim(), client_name: clientName },
            requireAuth: false,
        });
        this.token = res.token;
        return res;
    }

    async fetchCatalog({
        typeKey = '',
        q = '',
        containersOnly = true,
        limit = 100,
        offset = 0,
        mode = '',
        includeChildTypes = true,
    } = {}) {
        const params = new URLSearchParams();
        params.set('limit', String(limit));
        params.set('offset', String(offset));
        params.set('containers_only', containersOnly ? '1' : '0');
        if (typeKey) params.set('type_key', typeKey);
        if (q && q.trim()) params.set('q', q.trim());
        const cleanMode = String(mode || '').trim();
        if (cleanMode) params.set('mode', cleanMode);
        if (includeChildTypes === false) params.set('include_child_types', '0');
        return this._requestJson(`catalog/?${params.toString()}`);
    }

    async fetchAiTemplates() {
        try {
            return await this._requestJson('ai/templates/');
        } catch (err) {
            return { provider_enabled: false, templates: [], limits: {}, error: err?.message || '无法拉取 AI 模板' };
        }
    }

    async aiSuggest({
        typeKey,
        parentId,
        sourceName,
        markdown,
        existingTitle = '',
        existingTags = [],
        allowNewTags = true,
        templateKey = '',
        userInstruction = '',
    }) {
        const body = {
            type_key: typeKey,
            parent_id: Number(parentId),
            source_name: sourceName,
            markdown,
            existing_title: existingTitle,
            existing_tags: Array.isArray(existingTags) ? existingTags : [],
            allow_external_processing: true,
            allow_new_tags: Boolean(allowNewTags),
        };
        if (templateKey) body.template_key = templateKey;
        if (userInstruction) body.user_instruction = userInstruction.slice(0, 300);
        // 服务端元数据生成（含博客长文简介重写）最长预算 45s，前端放宽至 65s 避免提前抢跑超时
        return this._requestJson('ai/suggest/', { method: 'POST', jsonBody: body, timeout: 65000 });
    }

    async preflight({ typeKey, parentId, sourceName, markdown, assets, edits }) {
        return this._requestJson('preflight/', {
            method: 'POST',
            jsonBody: {
                type_key: typeKey,
                parent_id: Number(parentId),
                source_name: sourceName,
                markdown,
                assets,
                edits,
            },
        });
    }

    async createJob({ planToken, typeKey, parentId, sourceName, markdown, assets, edits, idempotencyKey }) {
        return this._requestJson('jobs/', {
            method: 'POST',
            extraHeaders: { 'Idempotency-Key': idempotencyKey },
            jsonBody: {
                plan_token: planToken,
                type_key: typeKey,
                parent_id: Number(parentId),
                source_name: sourceName,
                markdown,
                assets,
                edits,
            },
        });
    }

    async uploadAsset(jobId, asset, onChunkProgress = null) {
        // 24 KiB 原始字节分片（约 32 KiB Base64 JSON），彻底规避 AdGuard GM_xmlhttpRequest 既不支持 FormData
        // 又限制单次请求体（~64 KiB）的问题，同时在服务端完成精确大小与 SHA-256 校验。
        const CHUNK_BYTES = 24 * 1024;
        const bytes = asset.bytes instanceof Uint8Array ? asset.bytes : new Uint8Array(asset.bytes || []);
        const totalChunks = Math.max(1, Math.ceil(bytes.byteLength / CHUNK_BYTES));
        let lastResp = null;
        for (let idx = 0; idx < totalChunks; idx += 1) {
            const offset = idx * CHUNK_BYTES;
            const slice = bytes.subarray(offset, Math.min(offset + CHUNK_BYTES, bytes.byteLength));
            lastResp = await this._requestJson(`jobs/${jobId}/assets/`, {
                method: 'POST',
                jsonBody: {
                    asset_key: asset.asset_key,
                    filename: asset.filename,
                    content_type: asset.content_type || 'application/octet-stream',
                    chunk_index: idx,
                    total_chunks: totalChunks,
                    chunk_offset: offset,
                    content_base64: _uint8ToBase64(slice),
                },
                timeout: 60000,
            });
            if (onChunkProgress) onChunkProgress(idx + 1, totalChunks);
        }
        return lastResp;
    }

    async commitJob(jobId) {
        return this._requestJson(`jobs/${jobId}/commit/`, { method: 'POST', jsonBody: {}, timeout: 60000 });
    }

    adminEditUrl(editPath) {
        return new URL(editPath, `${this.origin}/`).href;
    }
}

async function downloadRemoteImagesForImport(imageItems, { refererUrl, maxImageBytes = 10 * 1024 * 1024, onProgress = null } = {}) {
    // 仅发给图片源站并携带 Referer（绕过微信/知乎/CSDN 防盗链），绝不携带博客 Bearer Token
    const readyAssets = [];
    const failedMap = {};
    const warnings = [];
    const total = imageItems.length;

    for (let idx = 0; idx < total; idx += 1) {
        const item = imageItems[idx];
        if (onProgress) onProgress(idx + 1, total, item.filename);
        try {
            const res = await gmHttpRequest({
                url: item.remote_url,
                method: 'GET',
                headers: refererUrl ? { Referer: refererUrl } : {},
                responseType: 'arraybuffer',
                timeout: 20000,
            });
            if (res.status < 200 || res.status >= 300 || !res.response) {
                throw new Error(`HTTP ${res.status}`);
            }
            const buf = res.response instanceof ArrayBuffer ? res.response : new Uint8Array(res.response).buffer;
            const bytes = new Uint8Array(buf);
            if (bytes.byteLength <= 0) throw new Error('空文件');
            if (bytes.byteLength > maxImageBytes) {
                throw new Error(`单图超过 ${(maxImageBytes / (1024 * 1024)).toFixed(0)} MiB 上限`);
            }
            const ctMatch = String(res.responseHeaders || '').match(/content-type:\s*([^\r\n;]+)/i);
            const ext = _detectImageExtFromBytes(bytes, ctMatch ? ctMatch[1] : '', item.ext);
            const digest = await sha256Hex(bytes);
            const filename = item.filename.replace(/\.[^.]+$/, `.${ext}`);
            readyAssets.push({
                asset_key: item.asset_key,
                media_type: 'image',
                filename,
                size: bytes.byteLength,
                sha256: digest,
                content_type: _mimeForExt(ext),
                bytes,
                blob: new Blob([bytes], { type: _mimeForExt(ext) }),
            });
        } catch (err) {
            failedMap[item.asset_key] = item.remote_url;
            warnings.push(`图片 ${item.filename} 抓取失败（${err.message}），已保留原外链`);
        }
    }

    return { readyAssets, failedMap, warnings };
}

// ===== tools/userscript/src/core/ui_shadow.js =====
// 闭模式 Shadow DOM 交互面板（完全隔离宿主 CSS 与恶意脚本，内置浅/深双套令牌与单色 SVG）

const STORAGE_KEY_CONFIG = 'myblog.webImporter.config.v1';
const STORAGE_KEY_HOTFIX = 'myblog.webImporter.hotfixSelectors.v1';
const AUTO_TPL_LABEL = '自动继承（按栏目 / 页面类型默认）';

const UI_ICONS = {
    upload: '<svg aria-hidden="true" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>',
    sparkle: '<svg aria-hidden="true" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3z"/></svg>',
    sliders: '<svg aria-hidden="true" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg>',
    sunMoon: '<svg aria-hidden="true" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/></svg>',
    close: '<svg aria-hidden="true" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
    download: '<svg aria-hidden="true" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>',
    external: '<svg aria-hidden="true" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>',
    chevron: '<svg aria-hidden="true" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>',
    copy: '<svg aria-hidden="true" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
};

function _gmRead(key, fallback) {
    try {
        if (typeof GM_getValue === 'function') {
            const v = GM_getValue(key, fallback);
            return (v && typeof v === 'object') ? { ...fallback, ...v } : fallback;
        }
    } catch (_err) { /* ignore */ }
    return { ...fallback };
}

function _gmWrite(key, value) {
    try {
        if (typeof GM_setValue === 'function') GM_setValue(key, value);
    } catch (_err) { /* ignore */ }
}

function readStoredConfig() {
    return _gmRead(STORAGE_KEY_CONFIG, {
        siteUrl: '',
        token: '',
        rememberToken: false,
        importRemoteImages: true,
        allowNewTags: true,
        containersOnly: true,
        theme: '',
        lastTypeKey: '',
        lastParentsByType: {},
    });
}

function saveStoredConfig(cfg) {
    const safe = {
        siteUrl: String(cfg.siteUrl || '').trim(),
        rememberToken: Boolean(cfg.rememberToken),
        importRemoteImages: cfg.importRemoteImages !== false,
        allowNewTags: cfg.allowNewTags !== false,
        containersOnly: cfg.containersOnly !== false,
        theme: String(cfg.theme || ''),
        lastTypeKey: String(cfg.lastTypeKey || ''),
        lastParentsByType: (cfg.lastParentsByType && typeof cfg.lastParentsByType === 'object') ? cfg.lastParentsByType : {},
    };
    if (safe.rememberToken && cfg.token) {
        safe.token = String(cfg.token).trim();
    }
    _gmWrite(STORAGE_KEY_CONFIG, safe);
}

function readHotfixSelector(host) {
    const map = _gmRead(STORAGE_KEY_HOTFIX, {});
    return String(map[host] || '').trim();
}

function saveHotfixSelector(host, selector) {
    const map = _gmRead(STORAGE_KEY_HOTFIX, {});
    const clean = String(selector || '').trim();
    if (clean) map[host] = clean;
    else delete map[host];
    _gmWrite(STORAGE_KEY_HOTFIX, map);
}

function triggerMarkdownDownload(markdown, title) {
    const safeName = String(title || 'article').replace(/[\\/:*?"<>|]+/g, '_').slice(0, 80) || 'article';
    const blob = new Blob([markdown], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${safeName}.md`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
}

function buildConversionOptions(fetchImgEnabled, { forLocalDownload = false, maxImages } = {}) {
    const keepImages = Boolean(fetchImgEnabled);
    const opts = {
        importRemoteImages: forLocalDownload ? false : keepImages,
        stripImages: !keepImages,
    };
    if (maxImages !== undefined) {
        opts.maxImages = maxImages;
    }
    return opts;
}

function copyTextSafe(text) {
    if (typeof GM_setClipboard === 'function') {
        GM_setClipboard(text, 'text');
        return Promise.resolve();
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
        return navigator.clipboard.writeText(text);
    }
    return Promise.reject(new Error('浏览器不支持自动写入剪贴板'));
}

function _highlightHostElement(el) {
    document.querySelectorAll('[data-myblog-highlight="1"]').forEach((n) => {
        n.removeAttribute('data-myblog-highlight');
        n.style.outline = '';
        n.style.outlineOffset = '';
    });
    if (el && el.nodeType === 1 && el.isConnected) {
        el.setAttribute('data-myblog-highlight', '1');
        el.style.outline = '3px solid #2563eb';
        el.style.outlineOffset = '5px';
        try { el.scrollIntoView({ behavior: 'smooth', block: 'nearest' }); } catch (_err) { /* ignore */ }
    }
}

function formatParentLabel(parent) {
    if (!parent) return '';
    const pathText = parent.breadcrumb_path || parent.breadcrumb || parent.title || '';
    return `${pathText} (ID ${parent.id})`;
}

function filterParentsLocally(items, query) {
    const kw = String(query || '').trim().toLowerCase();
    if (!kw) return Array.isArray(items) ? [...items] : [];
    return (Array.isArray(items) ? items : []).filter((p) => {
        const haystack = [
            p && p.id !== undefined && p.id !== null ? String(p.id) : '',
            p?.title || '',
            p?.breadcrumb_path || p?.breadcrumb || '',
            p?.url_path || '',
        ].join(' ').toLowerCase();
        return haystack.includes(kw);
    });
}

/**
 * 父栏目搜索与缓存控制器（独立于 DOM，便于单测验证）：
 * - 切换类型 / 切换仅显示栏目 / 搜索关键词统一走 mode='parents' & includeChildTypes=false 轻量接口；
 * - 为每个 typeKey 缓存无搜索词时的栏目容器列表与 parents_has_more 标志，
 *   当 containersOnly && !parentsHasMore 时直接在内存 0ms 瞬时过滤，不再发远程请求；
 * - 通过递增 parentRequestSeq 丢弃过期乱序响应；
 * - 用户主动输入搜索时绝不自动 selectParent 覆盖输入框中的搜索词。
 */
function createParentSearchController({
    fetchParents,
    getRememberedParentId = () => 0,
    onRender = () => {},
    onSelect = () => {},
    onError = () => {},
    setTimer = (fn, ms) => setTimeout(fn, ms),
    clearTimer = (id) => clearTimeout(id),
} = {}) {
    let parentRequestSeq = 0;
    let currentTypeKey = '';
    let containersOnly = true;
    let cacheByType = Object.create(null);
    let parentsList = [];
    let selectedParent = null;
    let isUserSearching = false;
    let loadState = 'idle'; // 'idle' | 'loading' | 'loaded' | 'error'
    let loadError = '';
    let lastQuery = '';
    let lastFailedParams = null;
    let debounceTimer = null;

    function cancelPendingDebounce() {
        if (debounceTimer !== null) {
            clearTimer(debounceTimer);
            debounceTimer = null;
        }
    }

    function getSnapshot() {
        return {
            parentsList: [...parentsList],
            selectedParent,
            loadState,
            loadError,
            isUserSearching,
            parentRequestSeq,
            currentTypeKey,
            containersOnly,
        };
    }

    function canLocalFilter(typeKey = currentTypeKey) {
        const cache = typeKey ? cacheByType[typeKey] : null;
        return Boolean(containersOnly && cache && cache.parentsHasMore === false);
    }

    function selectParent(parent, { updateInput = true, fromAuto = false } = {}) {
        selectedParent = parent || null;
        if (!fromAuto) {
            isUserSearching = false;
            cancelPendingDebounce();
        }
        onSelect(selectedParent, { updateInput, fromAuto });
    }

    function resetAll({ nextContainersOnly } = {}) {
        cancelPendingDebounce();
        parentRequestSeq += 1;
        currentTypeKey = '';
        if (typeof nextContainersOnly === 'boolean') containersOnly = nextContainersOnly;
        cacheByType = Object.create(null);
        parentsList = [];
        selectedParent = null;
        isUserSearching = false;
        loadState = 'idle';
        loadError = '';
        lastQuery = '';
        lastFailedParams = null;
    }

    async function loadParents({
        typeKey = currentTypeKey,
        q = '',
        containersOnly: nextContainersOnly = containersOnly,
        autoSelect = false,
    } = {}) {
        if (!typeKey) return { skipped: true };
        cancelPendingDebounce();
        const trimmedQ = String(q || '').trim();
        currentTypeKey = typeKey;
        containersOnly = Boolean(nextContainersOnly);
        lastQuery = trimmedQ;

        const seq = ++parentRequestSeq;
        loadState = 'loading';
        loadError = '';
        lastFailedParams = null;
        onRender(getSnapshot());

        try {
            const res = await fetchParents({
                typeKey,
                q: trimmedQ,
                containersOnly,
                limit: 200,
                mode: 'parents',
                includeChildTypes: false,
            });
            if (seq !== parentRequestSeq) {
                return { discarded: true, seq };
            }
            const list = Array.isArray(res?.parents) ? res.parents : [];
            const parentsHasMore = typeof res?.parents_has_more === 'boolean' ? res.parents_has_more : true;
            if (containersOnly && trimmedQ === '') {
                cacheByType[typeKey] = {
                    allContainers: [...list],
                    parentsHasMore,
                };
            }
            parentsList = list;
            loadState = 'loaded';
            loadError = '';
            lastFailedParams = null;

            // 仅在非主动搜索状态（如初始化或切换类型）下自动选中合理默认父栏目，绝不覆盖用户正在输入的搜索词
            if (autoSelect && !isUserSearching) {
                const rememberedId = Number(getRememberedParentId(typeKey) || 0);
                const stillCurrent = selectedParent && list.find((p) => p.id === selectedParent.id);
                const hit = stillCurrent || list.find((p) => p.id === rememberedId) || list[0] || null;
                selectParent(hit, { updateInput: true, fromAuto: true });
            }
            onRender(getSnapshot());
            return { discarded: false, seq, parents: list, parentsHasMore };
        } catch (err) {
            if (seq !== parentRequestSeq) {
                return { discarded: true, seq };
            }
            loadState = 'error';
            loadError = err && err.message ? err.message : String(err || '加载失败');
            lastFailedParams = { typeKey, q: trimmedQ, containersOnly, autoSelect };
            onRender(getSnapshot());
            onError(err);
            return { discarded: false, seq, error: err };
        }
    }

    async function switchType(typeKey, nextContainersOnly = containersOnly) {
        currentTypeKey = typeKey;
        containersOnly = Boolean(nextContainersOnly);
        isUserSearching = false;
        selectedParent = null;
        parentsList = [];
        onSelect(null, { updateInput: true, fromAuto: true });
        return loadParents({
            typeKey,
            q: '',
            containersOnly,
            autoSelect: true,
        });
    }

    async function setContainersOnly(checked, currentInputValue = '') {
        containersOnly = Boolean(checked);
        const q = isUserSearching ? String(currentInputValue || '').trim() : '';
        const autoSelect = !isUserSearching;
        return loadParents({
            typeKey: currentTypeKey,
            q,
            containersOnly,
            autoSelect,
        });
    }

    function handleSearchInput(rawValue, { debounceMs = 280 } = {}) {
        isUserSearching = true;
        const trimmed = String(rawValue || '').trim();
        lastQuery = trimmed;
        cancelPendingDebounce();

        if (canLocalFilter(currentTypeKey)) {
            // 本地 0ms 瞬时过滤，并递增值废止此前未返回的远程请求
            parentRequestSeq += 1;
            parentsList = filterParentsLocally(cacheByType[currentTypeKey].allContainers, trimmed);
            loadState = 'loaded';
            loadError = '';
            lastFailedParams = null;
            onRender(getSnapshot());
            return { mode: 'local', parents: parentsList };
        }

        loadState = 'loading';
        loadError = '';
        onRender(getSnapshot());
        debounceTimer = setTimer(() => {
            debounceTimer = null;
            if (!currentTypeKey) return;
            return loadParents({
                typeKey: currentTypeKey,
                q: trimmed,
                containersOnly,
                autoSelect: false,
            });
        }, debounceMs);
        return { mode: 'remote-debounced' };
    }

    function openMenu() {
        if (!isUserSearching && canLocalFilter(currentTypeKey)) {
            parentsList = [...cacheByType[currentTypeKey].allContainers];
            loadState = 'loaded';
            loadError = '';
        }
        onRender(getSnapshot());
    }

    async function retryLastLoad() {
        if (lastFailedParams) {
            return loadParents({
                ...lastFailedParams,
                autoSelect: Boolean(lastFailedParams.autoSelect && !isUserSearching),
            });
        }
        return loadParents({
            typeKey: currentTypeKey,
            q: isUserSearching ? lastQuery : '',
            containersOnly,
            autoSelect: !isUserSearching,
        });
    }

    return {
        getSnapshot,
        canLocalFilter,
        resetAll,
        loadParents,
        switchType,
        setContainersOnly,
        handleSearchInput,
        selectParent,
        openMenu,
        retryLastLoad,
        getCacheForType: (typeKey) => cacheByType[typeKey] || null,
    };
}

function mountUserscriptUI() {
    if (document.getElementById('myblog-userscript-host')) return;
    const hostEl = document.createElement('div');
    hostEl.id = 'myblog-userscript-host';
    (document.documentElement || document.body).appendChild(hostEl);

    // 闭模式 Shadow DOM：防宿主站点 CSS 污染，也防陌生页面脚本读取输入框中的令牌
    const shadow = hostEl.attachShadow({ mode: 'closed' });
    const version = SITE_RULES_CONFIG?.version || '1.0.0';

    shadow.innerHTML = `
      <style>
        :host { all: initial; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; }
        .mb-root {
          --bg: #ffffff; --surface: #f8fafc; --surface-hover: #f1f5f9;
          --text: #0f172a; --muted: #64748b; --border: #e2e8f0; --border-strong: #cbd5e1;
          --accent: #2563eb; --accent-hover: #1d4ed8; --accent-soft: #eff6ff;
          --success: #15803d; --warn: #b45309; --warn-soft: #fffbeb; --danger: #b91c1c;
          --shadow: 0 20px 48px rgba(15,23,42,0.16), 0 4px 12px rgba(15,23,42,0.08);
          color: var(--text); font-size: 13.5px; line-height: 1.5;
        }
        .mb-root[data-theme="dark"] {
          --bg: #0f172a; --surface: #1e293b; --surface-hover: #273549;
          --text: #f1f5f9; --muted: #94a3b8; --border: #334155; --border-strong: #475569;
          --accent: #3b82f6; --accent-hover: #60a5fa; --accent-soft: rgba(59,130,246,0.16);
          --success: #4ade80; --warn: #fbbf24; --warn-soft: rgba(245,158,11,0.15); --danger: #f87171;
          --shadow: 0 24px 56px rgba(0,0,0,0.55);
        }
        * { box-sizing: border-box; }
        .hidden { display: none !important; }
        .mb-fab {
          position: fixed; right: 20px; bottom: 76px; z-index: 2147483640;
          display: inline-flex; align-items: center; gap: 7px; height: 40px; padding: 0 14px;
          border-radius: 999px; border: 1px solid var(--border-strong); background: var(--bg);
          color: var(--text); font-size: 13px; font-weight: 600; cursor: pointer; box-shadow: var(--shadow);
          transition: transform 160ms cubic-bezier(0.22,1,0.36,1), border-color 160ms ease;
        }
        .mb-fab:hover { transform: translateY(-1px); border-color: var(--accent); color: var(--accent); }
        .mb-panel {
          position: fixed; right: 20px; bottom: 76px; z-index: 2147483641;
          width: min(440px, calc(100vw - 24px)); max-height: min(78vh, 740px);
          display: flex; flex-direction: column; background: var(--bg);
          border: 1px solid var(--border); border-radius: 12px; box-shadow: var(--shadow); overflow: hidden;
        }
        .mb-header {
          display: flex; align-items: center; justify-content: space-between;
          padding: 11px 14px; border-bottom: 1px solid var(--border); background: var(--surface);
        }
        .mb-brand { display: flex; align-items: center; gap: 7px; font-weight: 700; font-size: 14px; }
        .mb-version { font-size: 11px; font-weight: 500; color: var(--muted); font-variant-numeric: tabular-nums; }
        .mb-header-actions { display: flex; align-items: center; gap: 4px; }
        .mb-icon-btn {
          display: inline-flex; align-items: center; gap: 4px; height: 28px; padding: 0 8px;
          border-radius: 6px; border: 1px solid transparent; background: transparent;
          color: var(--muted); font-size: 12px; cursor: pointer;
          transition: background-color 150ms ease, color 150ms ease;
        }
        .mb-icon-btn:hover, .mb-icon-btn.active { background: var(--surface-hover); color: var(--text); border-color: var(--border); }
        .mb-conn-bar {
          display: flex; align-items: center; justify-content: space-between; gap: 8px;
          padding: 7px 14px; font-size: 12px; color: var(--muted); border-bottom: 1px solid var(--border);
        }
        .mb-conn-left { display: flex; align-items: center; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .mb-conn-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--success); margin-right: 6px; flex-shrink: 0; }
        .mb-link-btn { border: none; background: transparent; color: var(--accent); font-size: 12px; cursor: pointer; padding: 0; white-space: nowrap; }
        .mb-link-btn:hover { text-decoration: underline; }
        .mb-rescue { padding: 10px 14px; border-bottom: 1px solid var(--border); background: var(--surface); }
        .mb-rescue-title { font-size: 12px; font-weight: 600; margin-bottom: 6px; display: flex; justify-content: space-between; gap: 8px; }
        .mb-rescue-row { display: flex; gap: 6px; margin-bottom: 6px; }
        .mb-rescue-actions { display: flex; flex-wrap: wrap; gap: 6px; }
        .mb-body { padding: 12px 14px; overflow-y: auto; flex: 1; display: flex; flex-direction: column; gap: 10px; }
        .mb-field { display: flex; flex-direction: column; gap: 4px; }
        .mb-label { font-size: 12px; font-weight: 600; color: var(--muted); display: flex; justify-content: space-between; align-items: center; }
        .mb-input, .mb-select, .mb-textarea {
          width: 100%; border: 1px solid var(--border-strong); border-radius: 7px;
          background: var(--bg); color: var(--text); font-size: 13px; padding: 7px 10px; font-family: inherit;
          transition: border-color 150ms ease;
        }
        .mb-input:focus, .mb-select:focus, .mb-textarea:focus { outline: none; border-color: var(--accent); }
        .mb-textarea { resize: vertical; min-height: 88px; line-height: 1.5; }
        .mb-summary-count { font-weight: 400; font-variant-numeric: tabular-nums; }
        .mb-summary-count.is-warn { color: var(--warn); }
        .mb-seg { display: flex; flex-wrap: wrap; gap: 4px; padding: 3px; border-radius: 8px; background: var(--surface); border: 1px solid var(--border); }
        .mb-seg button {
          flex: 1 1 90px; border: none; border-radius: 6px; padding: 6px 6px; background: transparent;
          color: var(--muted); font-size: 12.5px; font-weight: 600; cursor: pointer;
          transition: background-color 150ms ease, color 150ms ease;
        }
        .mb-seg button.active { background: var(--bg); color: var(--accent); box-shadow: 0 1px 2px rgba(15,23,42,0.08); }
        .mb-combo { position: relative; }
        .mb-combo-menu {
          position: absolute; left: 0; right: 0; top: calc(100% + 4px); max-height: 180px; overflow-y: auto;
          background: var(--bg); border: 1px solid var(--border-strong); border-radius: 8px; box-shadow: var(--shadow); z-index: 30;
        }
        .mb-combo-item { padding: 7px 10px; font-size: 12.5px; cursor: pointer; border-bottom: 1px solid var(--border); }
        .mb-combo-item:last-child { border-bottom: none; }
        .mb-combo-item:hover, .mb-combo-item.selected { background: var(--accent-soft); color: var(--accent); }
        .mb-combo-state {
          padding: 9px 10px; font-size: 12.5px; color: var(--muted);
          display: flex; align-items: center; justify-content: space-between; gap: 8px;
        }
        .mb-combo-state.is-error { color: var(--danger); }
        .mb-combo-retry {
          border: 1px solid var(--border-strong); border-radius: 5px; background: var(--bg);
          color: var(--accent); font-size: 12px; font-weight: 600; padding: 2px 8px; cursor: pointer;
          flex-shrink: 0; transition: background-color 150ms ease, border-color 150ms ease;
        }
        .mb-combo-retry:hover { background: var(--accent-soft); border-color: var(--accent); }
        .mb-ai-strip { padding: 9px 10px; border-radius: 8px; background: var(--surface); border: 1px solid var(--border); display: flex; flex-direction: column; gap: 6px; }
        .mb-ai-row { display: flex; gap: 6px; align-items: center; }
        .mb-ai-note { font-size: 11.5px; color: var(--muted); }
        .mb-ai-diff { display: flex; flex-direction: column; gap: 6px; padding-top: 6px; border-top: 1px dashed var(--border-strong); }
        .mb-ai-diff-item { display: flex; flex-direction: column; gap: 4px; padding: 6px 8px; border-radius: 6px; background: var(--bg); border: 1px solid var(--border); font-size: 12px; }
        .mb-ai-diff-head { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
        .mb-ai-diff-label { font-weight: 600; color: var(--text); }
        .mb-ai-diff-val { color: var(--muted); overflow-wrap: anywhere; line-height: 1.45; }
        .mb-ai-diff-btns { display: flex; gap: 4px; flex-shrink: 0; }
        .mb-details { border-top: 1px solid var(--border); padding-top: 8px; }
        .mb-details summary { cursor: pointer; font-size: 12.5px; font-weight: 600; color: var(--muted); list-style: none; display: flex; align-items: center; justify-content: space-between; }
        .mb-details-body { margin-top: 8px; display: flex; flex-direction: column; gap: 8px; }
        .mb-warn-pill { font-size: 11px; color: var(--warn); background: var(--warn-soft); padding: 1px 6px; border-radius: 4px; font-weight: 600; margin-left: 6px; }
        .mb-check-row { display: flex; align-items: center; gap: 6px; font-size: 12.5px; color: var(--text); cursor: pointer; }
        .mb-btn {
          display: inline-flex; align-items: center; justify-content: center; gap: 5px; height: 32px; padding: 0 11px;
          border-radius: 7px; border: 1px solid var(--border-strong); background: var(--bg); color: var(--text);
          font-size: 12.5px; font-weight: 600; cursor: pointer; white-space: nowrap;
          transition: background-color 150ms ease, border-color 150ms ease;
        }
        .mb-btn:hover { background: var(--surface-hover); }
        .mb-btn-sm { height: 27px; padding: 0 9px; font-size: 12px; }
        .mb-btn-primary { background: var(--accent); border-color: var(--accent); color: #fff; }
        .mb-btn-primary:hover { background: var(--accent-hover); border-color: var(--accent-hover); }
        .mb-btn-success { background: var(--success); border-color: var(--success); color: #fff; text-decoration: none; }
        .mb-btn:disabled { opacity: 0.5; cursor: not-allowed; }
        .mb-footer { border-top: 1px solid var(--border); background: var(--surface); padding: 10px 14px; display: flex; flex-direction: column; gap: 8px; }
        .mb-status { font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
        .mb-status.ok { color: var(--success); font-weight: 600; }
        .mb-status.warn { color: var(--warn); }
        .mb-status.err { color: var(--danger); font-weight: 600; }
        .mb-progress { height: 4px; border-radius: 99px; background: var(--border); overflow: hidden; }
        .mb-progress-fill { height: 100%; background: var(--accent); width: 0%; transition: width 200ms ease; }
        .mb-footer-actions { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
        .mb-footer-right { display: flex; gap: 6px; }
        @media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
      </style>

      <div class="mb-root" id="mb-root" data-theme="light">
        <button class="mb-fab" id="mb-fab" type="button" aria-label="打开 myblog 网页导入助手">
          ${UI_ICONS.upload}<span>导入到 myblog</span>
        </button>

        <section class="mb-panel hidden" id="mb-panel" aria-label="myblog 网页导入助手">
          <header class="mb-header">
            <div class="mb-brand">
              ${UI_ICONS.upload}
              <span>myblog 网页导入</span>
              <span class="mb-version">v${version}</span>
            </div>
            <div class="mb-header-actions">
              <button class="mb-icon-btn" id="mb-btn-rescue" type="button" title="网站改版时临时调整抓取区域">${UI_ICONS.sliders}<span>调整抓取</span></button>
              <button class="mb-icon-btn" id="mb-btn-theme" type="button" title="切换白天/黑夜模式">${UI_ICONS.sunMoon}</button>
              <button class="mb-icon-btn" id="mb-btn-close" type="button" title="收起面板">${UI_ICONS.close}</button>
            </div>
          </header>

          <div class="mb-conn-bar hidden" id="mb-conn-bar">
            <div class="mb-conn-left"><span class="mb-conn-dot"></span><span id="mb-conn-text"></span></div>
            <button class="mb-link-btn" id="mb-btn-reconnect" type="button">切换 / 重配</button>
          </div>

          <div class="mb-rescue hidden" id="mb-rescue">
            <div class="mb-rescue-title">
              <span>应急抓取覆盖（目标站改版时可临时热修）</span>
              <span id="mb-rescue-cur" style="color:var(--muted);font-weight:400"></span>
            </div>
            <div class="mb-rescue-row">
              <input class="mb-input" id="mb-selector-input" placeholder="输入 CSS 选择器，如 article.main 或 #content" />
              <button class="mb-btn mb-btn-sm" id="mb-btn-apply-sel" type="button">高亮重抓</button>
            </div>
            <div class="mb-rescue-actions">
              <button class="mb-btn mb-btn-sm" id="mb-btn-selection" type="button">选中文本</button>
              <button class="mb-btn mb-btn-sm" id="mb-btn-fallback" type="button">最大文本块</button>
              <button class="mb-btn mb-btn-sm" id="mb-btn-clear-hotfix" type="button">清除热修</button>
              <button class="mb-btn mb-btn-sm" id="mb-btn-diag" type="button">${UI_ICONS.copy}<span>复制诊断 JSON</span></button>
            </div>
          </div>

          <div class="mb-body" id="mb-view-pair">
            <div class="mb-field">
              <label class="mb-label">myblog 站点地址</label>
              <input class="mb-input" id="mb-site-url" placeholder="http://192.168.20.5:8000 或 https://your-blog.com" />
            </div>
            <div class="mb-field">
              <label class="mb-label">10 分钟配对码（PAIR-...）或导入令牌（mdimp_...）</label>
              <input class="mb-input" id="mb-auth-input" type="password" autocomplete="off" placeholder="从后台「Markdown 导入令牌」复制粘贴" />
            </div>
            <label class="mb-check-row">
              <input type="checkbox" id="mb-remember" />
              <span>记住令牌到油猴隔离存储（不勾选则仅本次页面有效）</span>
            </label>
            <div style="display:flex;gap:6px;">
              <button class="mb-btn mb-btn-primary" id="mb-btn-do-connect" type="button" style="flex:1">连接站点并拉取页面类型与 AI 模板</button>
              <button class="mb-btn" id="mb-btn-clear-tok" type="button">清令牌</button>
            </div>
            <div class="mb-status" id="mb-pair-status">请从后台「Markdown 导入令牌」生成配对码，全程经油猴特权通道通信，不受跨域限制。</div>
          </div>

          <div class="mb-body hidden" id="mb-view-main">
            <div class="mb-field">
              <div class="mb-label">
                <span>目标页面类型（服务端动态下发）</span>
                <span id="mb-extract-stats" style="font-weight:400"></span>
              </div>
              <div class="mb-seg" id="mb-type-seg"></div>
            </div>

            <div class="mb-field">
              <label class="mb-label">
                <span>目标父栏目（输入搜索或点击展开）</span>
                <label style="font-weight:400;display:inline-flex;align-items:center;gap:4px;cursor:pointer;">
                  <input type="checkbox" id="mb-containers-only" checked />仅显示栏目
                </label>
              </label>
              <div class="mb-combo">
                <input class="mb-input" id="mb-parent-input" autocomplete="off" placeholder="输入栏目名称或 ID 搜索…" />
                <div class="mb-combo-menu hidden" id="mb-parent-menu"></div>
              </div>
            </div>

            <div class="mb-field">
              <label class="mb-label">标题</label>
              <input class="mb-input" id="mb-title" maxlength="255" />
            </div>
            <div class="mb-field">
              <div class="mb-label">
                <label for="mb-summary" id="mb-summary-label">简介 / 摘要</label>
                <span id="mb-summary-count" class="mb-summary-count">0 字</span>
              </div>
              <textarea class="mb-textarea" id="mb-summary"></textarea>
            </div>
            <div class="mb-field">
              <label class="mb-label">
                <span>标签（逗号分隔，自动对齐全站词库）</span>
                <label style="font-weight:400;display:inline-flex;align-items:center;gap:4px;cursor:pointer;">
                  <input type="checkbox" id="mb-allow-new-tags" checked />允许新标签
                </label>
              </label>
              <input class="mb-input" id="mb-tags" />
            </div>

            <div class="mb-ai-strip">
              <div class="mb-ai-row">
                <select class="mb-select" id="mb-ai-tpl" style="flex:1"></select>
                <button class="mb-btn mb-btn-sm" id="mb-btn-ai" type="button">${UI_ICONS.sparkle}<span>AI 补全</span></button>
              </div>
              <input class="mb-input" id="mb-ai-inst" maxlength="300" placeholder="可选补充指令（如：偏公文提纲风、提炼 3 个核心标签）" />
              <div class="mb-ai-note" id="mb-ai-note">空框将自动填充；已有内容（如原文标题/日期）绝不直接覆盖，需确认后采用。</div>
              <div class="mb-ai-diff hidden" id="mb-ai-diff"></div>
            </div>

            <details class="mb-details" id="mb-extra-details">
              <summary>
                <span>更多页面字段<span class="mb-warn-pill hidden" id="mb-extra-warn">发布前需补齐</span></span>
                ${UI_ICONS.chevron}
              </summary>
              <div class="mb-details-body" id="mb-extra-fields"></div>
            </details>

            <label class="mb-check-row">
              <input type="checkbox" id="mb-fetch-img" checked />
              <span id="mb-fetch-img-label">抓图转存到博客媒体库（自动防盗链 · 单篇上限 50 图；取消则不保留图片链接）</span>
            </label>
          </div>

          <footer class="mb-footer hidden" id="mb-footer">
            <div class="mb-progress hidden" id="mb-progress"><div class="mb-progress-fill" id="mb-progress-fill"></div></div>
            <div class="mb-status" id="mb-status">准备就绪</div>
            <div class="mb-footer-actions">
              <button class="mb-btn mb-btn-sm" id="mb-btn-dl" type="button">${UI_ICONS.download}<span>下载 .md</span></button>
              <div class="mb-footer-right">
                <button class="mb-btn" id="mb-btn-preflight" type="button">1) 预检</button>
                <button class="mb-btn mb-btn-primary" id="mb-btn-commit" type="button" disabled>2) 创建草稿</button>
                <a class="mb-btn mb-btn-success hidden" id="mb-btn-open-admin" target="_blank" rel="noopener noreferrer">
                  ${UI_ICONS.external}<span>进入后台编辑</span>
                </a>
              </div>
            </div>
          </footer>
        </section>
      </div>
    `;

    const $ = (id) => shadow.getElementById(id);
    const cfg = readStoredConfig();
    const prefersDark = typeof window !== 'undefined' && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
    $('mb-root').dataset.theme = cfg.theme || (prefersDark ? 'dark' : 'light');
    $('mb-site-url').value = cfg.siteUrl || '';
    $('mb-auth-input').value = cfg.rememberToken ? (cfg.token || '') : '';
    $('mb-remember').checked = Boolean(cfg.rememberToken);
    $('mb-fetch-img').checked = cfg.importRemoteImages !== false;
    $('mb-allow-new-tags').checked = cfg.allowNewTags !== false;
    $('mb-containers-only').checked = cfg.containersOnly !== false;

    let client = null;
    let actorInfo = { username: '', is_superuser: false, can_use_ai: true };
    let catalogTypes = {};
    let catalogLimits = { max_assets_per_job: 50, max_image_bytes: 10 * 1024 * 1024 };
    let currentTypeKey = '';
    let selectedParent = null;
    let extraFieldRefs = {};
    let articleTarget = null;
    let converted = null;
    let preparedState = null;

    function updateSummaryCounter() {
        const len = $('mb-summary').value.trim().length;
        const countEl = $('mb-summary-count');
        if (!countEl) return;
        const isBlog = currentTypeKey === 'blog_page';
        if (isBlog && len > 500) {
            countEl.textContent = `${len} 字（超过 500 字建议精简）`;
            countEl.classList.add('is-warn');
        } else {
            countEl.textContent = `${len} 字`;
            countEl.classList.remove('is-warn');
        }
    }

    function syncAiButtonState() {
        $('mb-btn-ai').disabled = !selectedParent || !actorInfo.can_use_ai;
    }

    function setStatus(text, kind = '') {
        const el = $('mb-status');
        el.className = `mb-status${kind ? ` ${kind}` : ''}`;
        el.textContent = text;
    }
    function setPairStatus(text, kind = '') {
        const el = $('mb-pair-status');
        el.className = `mb-status${kind ? ` ${kind}` : ''}`;
        el.textContent = text;
    }
    function setProgress(pct, visible = true) {
        $('mb-progress').classList.toggle('hidden', !visible);
        $('mb-progress-fill').style.width = `${Math.max(0, Math.min(100, pct))}%`;
    }
    function resetPrepared() {
        preparedState = null;
        $('mb-btn-commit').disabled = true;
        $('mb-btn-commit').classList.remove('hidden');
        $('mb-btn-open-admin').classList.add('hidden');
        setProgress(0, false);
    }
    function clearAiDiff() {
        const box = $('mb-ai-diff');
        if (!box) return;
        box.replaceChildren();
        box.classList.add('hidden');
    }
    function showPairView() {
        $('mb-view-pair').classList.remove('hidden');
        $('mb-view-main').classList.add('hidden');
        $('mb-conn-bar').classList.add('hidden');
        $('mb-footer').classList.add('hidden');
    }
    function showMainView() {
        $('mb-view-pair').classList.add('hidden');
        $('mb-view-main').classList.remove('hidden');
        $('mb-conn-bar').classList.remove('hidden');
        $('mb-footer').classList.remove('hidden');
    }

    function runExtraction(opts = {}) {
        resetPrepared();
        const savedHotfix = (!opts.ignoreHotfix && !opts.customSelector && !opts.useSelection && !opts.forceFallback)
            ? readHotfixSelector(location.host)
            : '';
        articleTarget = resolveArticleTarget({
            customSelector: opts.customSelector || savedHotfix,
            useSelection: Boolean(opts.useSelection),
            forceFallback: Boolean(opts.forceFallback),
        });
        const fetchImgEnabled = $('mb-fetch-img').checked;
        converted = convertTargetToMarkdown(
            articleTarget,
            buildConversionOptions(fetchImgEnabled, {
                maxImages: Number(catalogLimits.max_assets_per_job || 50),
            })
        );
        $('mb-title').value = articleTarget.title;
        // 简介默认保持留空（将摘录提示放 placeholder），便于 AI 直接自动填充；若用户手动填过则保留不覆盖
        $('mb-summary').placeholder = converted.introGuess
            ? `留空可点「AI 补全」自动生成，或手动输入摘要（首段参考：${converted.introGuess.slice(0, 60)}…）`
            : '留空可点「AI 补全」自动生成摘要';
        if (opts.clearManualFields) {
            $('mb-summary').value = '';
            $('mb-tags').value = '';
        }
        updateSummaryCounter();
        clearAiDiff();
        if (extraFieldRefs.authored_on && articleTarget.authoredOn) {
            extraFieldRefs.authored_on.setValue(articleTarget.authoredOn);
        }
        const imgLabel = !fetchImgEnabled
            ? '已跳过图片（不保留外链）'
            : (converted.overflowImages > 0
                ? `${converted.images.length} 图（+${converted.overflowImages} 超限保留外链）`
                : `${converted.images.length} 图`);
        $('mb-extract-stats').textContent = `正文 ${converted.charCount} 字 · ${imgLabel}`;
        $('mb-rescue-cur').textContent = `当前: ${articleTarget.matchedSelector}`;
        $('mb-selector-input').value = articleTarget.matchedSelector.startsWith(':') ? '' : articleTarget.matchedSelector;
        if (client) {
            const userTag = actorInfo.username ? ` (${actorInfo.username})` : '';
            $('mb-conn-text').textContent = `已连接 ${client.origin}${userTag} · 命中「${articleTarget.matchedVariant}」`;
        }
        if (!fetchImgEnabled) {
            setStatus(`已提取正文（${converted.charCount} 字，已按设置跳过图片与外链），请点「1) 预检」。`);
        } else {
            const overflowNote = converted.overflowImages > 0
                ? `；超出单篇 ${catalogLimits.max_assets_per_job || 50} 图上限的 ${converted.overflowImages} 张将保留原外链`
                : '';
            setStatus(`已提取正文（${converted.charCount} 字、${converted.images.length} 张待转存图片${overflowNote}），请点「1) 预检」。`);
        }
    }

    function renderExtraFields(typeKey, autoExpand = false) {
        const schema = catalogTypes[typeKey];
        const box = $('mb-extra-fields');
        box.replaceChildren();
        extraFieldRefs = {};
        if (!schema) return;

        const coreNames = new Set(['title', 'intro', 'summary', 'tags', 'cover']);
        const hasIntro = (schema.fields || []).some((f) => f.name === 'intro');
        $('mb-summary-label').textContent = hasIntro ? '文章简介（intro）' : '摘要说明（summary）';

        let hasReqOrWarn = false;
        for (const f of (schema.fields || [])) {
            if (coreNames.has(f.name)) continue;
            const wrap = document.createElement('div');
            wrap.className = 'mb-field';
            const lbl = document.createElement('label');
            lbl.className = 'mb-label';
            lbl.textContent = `${f.label}${f.required ? ' *' : ''}`;
            wrap.appendChild(lbl);

            let getValue = () => '';
            let setValue = () => {};
            if (f.field_type === 'select') {
                const sel = document.createElement('select');
                sel.className = 'mb-select';
                if (!f.required) {
                    const emptyOpt = document.createElement('option');
                    emptyOpt.value = '';
                    emptyOpt.textContent = '（留空 / 默认）';
                    sel.appendChild(emptyOpt);
                }
                for (const c of (f.choices || [])) {
                    const opt = document.createElement('option');
                    opt.value = String(c[0]);
                    opt.textContent = c[1] && c[1] !== c[0] ? `${c[1]} (${c[0]})` : String(c[0]);
                    sel.appendChild(opt);
                }
                if (f.default !== null && f.default !== undefined) sel.value = String(f.default);
                sel.addEventListener('change', resetPrepared);
                wrap.appendChild(sel);
                getValue = () => sel.value;
                setValue = (v) => { sel.value = String(v || ''); };
            } else {
                const inp = document.createElement('input');
                inp.className = 'mb-input';
                inp.type = f.field_type === 'date' ? 'date' : (f.field_type === 'integer' ? 'number' : (f.field_type === 'url' ? 'url' : 'text'));
                if (f.name === 'authored_on') {
                    inp.value = articleTarget?.authoredOn || new Date().toISOString().slice(0, 10);
                } else if (f.default !== null && f.default !== undefined) {
                    inp.value = String(f.default);
                }
                inp.addEventListener('input', resetPrepared);
                wrap.appendChild(inp);
                getValue = () => inp.value.trim();
                setValue = (v) => { inp.value = String(v || ''); };
            }
            if (f.help_text) {
                const hint = document.createElement('div');
                hint.style.cssText = 'font-size:11px;color:var(--muted);';
                hint.textContent = f.help_text;
                wrap.appendChild(hint);
            }
            if (f.required) hasReqOrWarn = true;
            extraFieldRefs[f.name] = { def: f, getValue, setValue };
            box.appendChild(wrap);
        }
        $('mb-extra-warn').classList.toggle('hidden', !hasReqOrWarn);
        $('mb-extra-details').open = Boolean(autoExpand || hasReqOrWarn);
    }

    function renderParentMenu(snapshot) {
        const menu = $('mb-parent-menu');
        menu.replaceChildren();
        const state = snapshot || parentSearch.getSnapshot();

        if (state.loadState === 'loading') {
            const loadingRow = document.createElement('div');
            loadingRow.className = 'mb-combo-state';
            loadingRow.setAttribute('data-parent-state', 'loading');
            loadingRow.textContent = '加载父栏目中…';
            menu.appendChild(loadingRow);
            return;
        }

        if (state.loadState === 'error') {
            const errRow = document.createElement('div');
            errRow.className = 'mb-combo-state is-error';
            errRow.setAttribute('data-parent-state', 'error');
            const msgSpan = document.createElement('span');
            msgSpan.textContent = state.loadError
                ? `加载失败：${state.loadError}`
                : '加载失败（可点击重试）';
            const retryBtn = document.createElement('button');
            retryBtn.type = 'button';
            retryBtn.className = 'mb-combo-retry';
            retryBtn.textContent = '点击重试';
            retryBtn.addEventListener('mousedown', (e) => {
                e.preventDefault();
                parentSearch.retryLastLoad().catch(() => {});
            });
            errRow.appendChild(msgSpan);
            errRow.appendChild(retryBtn);
            menu.appendChild(errRow);
            return;
        }

        const items = state.parentsList || [];
        if (!items.length) {
            const empty = document.createElement('div');
            empty.className = 'mb-combo-state';
            empty.setAttribute('data-parent-state', 'empty');
            empty.textContent = '未找到匹配父栏目';
            menu.appendChild(empty);
            return;
        }

        items.forEach((p) => {
            const div = document.createElement('div');
            div.className = `mb-combo-item${selectedParent && selectedParent.id === p.id ? ' selected' : ''}`;
            div.dataset.parentId = String(p.id);
            div.textContent = formatParentLabel(p);
            div.addEventListener('mousedown', (e) => {
                e.preventDefault();
                parentSearch.selectParent(p, { updateInput: true, fromAuto: false });
                menu.classList.add('hidden');
            });
            menu.appendChild(div);
        });
    }

    function applySelectedParent(p, { updateInput = true } = {}) {
        selectedParent = p;
        if (updateInput) {
            $('mb-parent-input').value = p ? formatParentLabel(p) : '';
        }
        syncAiButtonState();
        if (p && currentTypeKey) {
            cfg.lastParentsByType = { ...(cfg.lastParentsByType || {}), [currentTypeKey]: p.id };
            saveStoredConfig(cfg);
        }
        resetPrepared();
    }

    const parentSearch = createParentSearchController({
        fetchParents: (params) => {
            if (!client) return Promise.reject(new Error('尚未连接站点'));
            return client.fetchCatalog(params);
        },
        getRememberedParentId: (typeKey) => Number((cfg.lastParentsByType || {})[typeKey] || 0),
        onRender: (snapshot) => {
            if (!$('mb-parent-menu').classList.contains('hidden')) {
                renderParentMenu(snapshot);
            }
        },
        onSelect: (parent, opts) => {
            applySelectedParent(parent, opts);
        },
        onError: (err) => {
            setStatus(`拉取父栏目失败：${err && err.message ? err.message : err}`, 'err');
        },
    });

    async function switchPageType(typeKey) {
        currentTypeKey = typeKey;
        cfg.lastTypeKey = typeKey;
        saveStoredConfig(cfg);
        shadow.querySelectorAll('#mb-type-seg button').forEach((b) => {
            b.classList.toggle('active', b.dataset.typeKey === typeKey);
        });
        clearAiDiff();
        renderExtraFields(typeKey, false);
        updateSummaryCounter();
        resetPrepared();
        await parentSearch.switchType(typeKey, $('mb-containers-only').checked);
    }

    function collectEdits() {
        const schema = catalogTypes[currentTypeKey] || {};
        const hasIntro = (schema.fields || []).some((f) => f.name === 'intro');
        const edits = { allow_new_tags: Boolean($('mb-allow-new-tags').checked) };
        const title = $('mb-title').value.trim();
        if (title) edits.title = title;
        const summary = $('mb-summary').value.trim();
        if (summary) edits[hasIntro ? 'intro' : 'summary'] = summary;
        const tags = $('mb-tags').value.trim();
        if (tags) edits.tags = tags;
        for (const [fname, ref] of Object.entries(extraFieldRefs)) {
            const v = ref.getValue();
            if (!v) continue;
            edits[fname] = ref.def.field_type === 'integer' ? (Number.parseInt(v, 10) || v) : v;
        }
        return edits;
    }

    async function connectSiteFlow() {
        const rawUrl = $('mb-site-url').value.trim();
        const secret = $('mb-auth-input').value.trim();
        if (!rawUrl || !secret) {
            setPairStatus('请先填写站点地址与配对码或导入令牌。', 'err');
            return;
        }
        $('mb-btn-do-connect').disabled = true;
        setPairStatus('正在经油猴特权通道连接站点…');
        try {
            const nextClient = new MyblogImportApiClient(rawUrl);
            if (secret.toUpperCase().startsWith('PAIR-')) {
                const pairRes = await nextClient.exchangePairCode(secret);
                $('mb-auth-input').value = pairRes.token;
            } else {
                nextClient.token = secret;
            }
            const [catalog, tplResp] = await Promise.all([
                nextClient.fetchCatalog(),
                nextClient.fetchAiTemplates(),
            ]);
            client = nextClient;
            parentSearch.resetAll({ nextContainersOnly: $('mb-containers-only').checked });
            actorInfo = catalog.actor || { username: '', is_superuser: false, can_use_ai: true };
            catalogLimits = catalog.limits || catalogLimits;
            $('mb-fetch-img-label').textContent = `抓图转存到博客媒体库（防盗链 · 上限 ${catalogLimits.max_assets_per_job || 50} 图 / 单图 ${Math.round((catalogLimits.max_image_bytes || 10485760) / 1048576)} MiB；取消则不保留图片链接）`;

            cfg.siteUrl = client.origin;
            cfg.rememberToken = Boolean($('mb-remember').checked);
            cfg.token = cfg.rememberToken ? client.token : '';
            saveStoredConfig(cfg);

            // 动态渲染页面类型切换器
            catalogTypes = {};
            const seg = $('mb-type-seg');
            seg.replaceChildren();
            for (const t of (catalog.types || [])) {
                catalogTypes[t.type_key] = t;
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.dataset.typeKey = t.type_key;
                btn.textContent = t.label.replace(/\s*\([^)]*\)\s*$/, '');
                btn.addEventListener('click', () => { switchPageType(t.type_key).catch((e) => setStatus(e.message, 'err')); });
                seg.appendChild(btn);
            }

            // 填充 AI 提示词模板下拉
            const tplSel = $('mb-ai-tpl');
            tplSel.replaceChildren();
            const addOpt = (lbl, key) => {
                const o = document.createElement('option');
                o.value = key;
                o.textContent = lbl;
                tplSel.appendChild(o);
            };
            addOpt(AUTO_TPL_LABEL, '');
            const tpls = tplResp.templates || [];
            tpls.forEach((t) => addOpt(`${t.label || t.id} (${t.id})`, t.id));
            if (!actorInfo.can_use_ai) {
                $('mb-ai-note').textContent = `当前令牌账号（${actorInfo.username || '未授权'}）没有 AI 助手权限，请用超管或已授权账号重新生成配对码连接。`;
            } else if (tplResp.error) {
                $('mb-ai-note').textContent = `AI 模板列表拉取失败（${tplResp.error}），仍可尝试按栏目默认模板补全。`;
            } else {
                $('mb-ai-note').textContent = catalog.ai_enabled
                    ? `已同步 ${tpls.length} 套 AI 模板；默认随所选栏目自动继承。`
                    : '站点外部 AI 未开启：博客简介需外部 AI 生成（不会本地截断填充），其余字段将按站点规则兜底。';
            }
            syncAiButtonState();

            showMainView();
            runExtraction();
            const typeKeys = Object.keys(catalogTypes);
            const preferredType = (cfg.lastTypeKey && catalogTypes[cfg.lastTypeKey]) ? cfg.lastTypeKey : typeKeys[0];
            if (preferredType) await switchPageType(preferredType);
        } catch (err) {
            setPairStatus(`连接失败：${err.message}`, 'err');
        } finally {
            $('mb-btn-do-connect').disabled = false;
        }
    }

    // 事件绑定
    $('mb-fab').addEventListener('click', () => {
        $('mb-fab').classList.add('hidden');
        $('mb-panel').classList.remove('hidden');
        if (!client && cfg.siteUrl && cfg.rememberToken && cfg.token) {
            connectSiteFlow();
        }
    });
    $('mb-btn-close').addEventListener('click', () => {
        _highlightHostElement(null);
        $('mb-panel').classList.add('hidden');
        $('mb-fab').classList.remove('hidden');
    });
    $('mb-btn-theme').addEventListener('click', () => {
        const next = $('mb-root').dataset.theme === 'dark' ? 'light' : 'dark';
        $('mb-root').dataset.theme = next;
        cfg.theme = next;
        saveStoredConfig(cfg);
    });
    $('mb-btn-reconnect').addEventListener('click', () => {
        _highlightHostElement(null);
        showPairView();
    });
    $('mb-btn-do-connect').addEventListener('click', connectSiteFlow);
    $('mb-btn-clear-tok').addEventListener('click', () => {
        cfg.token = '';
        cfg.rememberToken = false;
        saveStoredConfig(cfg);
        $('mb-auth-input').value = '';
        $('mb-remember').checked = false;
        client = null;
        parentSearch.resetAll({ nextContainersOnly: $('mb-containers-only').checked });
        setPairStatus('本地已保存的令牌已彻底清除。', 'ok');
    });

    $('mb-btn-rescue').addEventListener('click', () => {
        const opened = !$('mb-rescue').classList.toggle('hidden');
        $('mb-btn-rescue').classList.toggle('active', opened);
        _highlightHostElement(opened ? articleTarget?.element : null);
    });
    $('mb-btn-apply-sel').addEventListener('click', () => {
        const sel = $('mb-selector-input').value.trim();
        if (!sel) return setStatus('请输入 CSS 选择器后再点击「高亮重抓」。', 'warn');
        try {
            runExtraction({ customSelector: sel });
            saveHotfixSelector(location.host, sel);
            _highlightHostElement(articleTarget.element);
            setStatus(`已使用选择器「${sel}」重抓并保存为本域名热修（${converted.charCount} 字）。`, 'ok');
        } catch (err) {
            setStatus(err.message, 'err');
        }
    });
    $('mb-btn-selection').addEventListener('click', () => {
        try {
            runExtraction({ useSelection: true });
            _highlightHostElement(null);
            setStatus(`已按当前鼠标选中文本提取（${converted.charCount} 字）。`, 'ok');
        } catch (err) {
            setStatus(err.message, 'warn');
        }
    });
    $('mb-btn-fallback').addEventListener('click', () => {
        try {
            runExtraction({ forceFallback: true });
            _highlightHostElement(articleTarget.element);
            setStatus(`已使用最大文本块兜底提取（${converted.charCount} 字）。`, 'ok');
        } catch (err) {
            setStatus(err.message, 'err');
        }
    });
    $('mb-btn-clear-hotfix').addEventListener('click', () => {
        saveHotfixSelector(location.host, '');
        try {
            runExtraction({ ignoreHotfix: true });
            _highlightHostElement(articleTarget.element);
            setStatus('已清除本域名本地热修并恢复默认站点规则。', 'ok');
        } catch (err) {
            setStatus(err.message, 'err');
        }
    });
    $('mb-btn-diag').addEventListener('click', () => {
        const report = JSON.stringify(buildDiagnosticReport(articleTarget), null, 2);
        copyTextSafe(report)
            .then(() => setStatus('已复制脱敏 DOM 诊断 JSON，可用于更新 sites.json。', 'ok'))
            .catch((e) => setStatus(`复制失败：${e.message}`, 'err'));
    });

    $('mb-parent-input').addEventListener('focus', () => {
        $('mb-parent-menu').classList.remove('hidden');
        parentSearch.openMenu();
    });
    $('mb-parent-input').addEventListener('input', (e) => {
        const val = e.target.value;
        $('mb-parent-menu').classList.remove('hidden');
        if (client && currentTypeKey) {
            parentSearch.handleSearchInput(val, { debounceMs: 280 });
        }
    });
    $('mb-parent-input').addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            $('mb-parent-menu').classList.add('hidden');
        } else if (e.key === 'Enter') {
            e.preventDefault();
            const first = $('mb-parent-menu').querySelector('.mb-combo-item[data-parent-id]');
            if (first) first.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
        }
    });
    $('mb-parent-input').addEventListener('blur', () => {
        setTimeout(() => $('mb-parent-menu').classList.add('hidden'), 150);
    });
    $('mb-containers-only').addEventListener('change', () => {
        cfg.containersOnly = $('mb-containers-only').checked;
        saveStoredConfig(cfg);
        if (client && currentTypeKey) {
            parentSearch.setContainersOnly($('mb-containers-only').checked, $('mb-parent-input').value).catch(() => {});
        }
    });
    $('mb-fetch-img').addEventListener('change', () => {
        cfg.importRemoteImages = $('mb-fetch-img').checked;
        saveStoredConfig(cfg);
        if (articleTarget) runExtraction();
    });
    $('mb-allow-new-tags').addEventListener('change', () => {
        cfg.allowNewTags = $('mb-allow-new-tags').checked;
        saveStoredConfig(cfg);
        resetPrepared();
    });
    ['mb-title', 'mb-summary', 'mb-tags'].forEach((id) => $(id).addEventListener('input', resetPrepared));
    $('mb-summary').addEventListener('input', updateSummaryCounter);

    $('mb-btn-dl').addEventListener('click', () => {
        try {
            if (!articleTarget) runExtraction();
            const keepImages = $('mb-fetch-img').checked;
            const localMd = convertTargetToMarkdown(
                articleTarget,
                buildConversionOptions(keepImages, { forLocalDownload: true })
            ).markdown;
            triggerMarkdownDownload(localMd, $('mb-title').value.trim() || articleTarget.title);
            setStatus(
                keepImages
                    ? '已开始下载本地 .md 文件（保留原图片外链）。'
                    : '已开始下载本地 .md 文件（已按设置移除图片）。',
                'ok'
            );
        } catch (err) {
            setStatus(`下载失败：${err.message}`, 'err');
        }
    });

    $('mb-btn-ai').addEventListener('click', async () => {
        if (!actorInfo.can_use_ai) {
            return setStatus('当前令牌账号没有 AI 助手权限（需超管或授予 content_ai.use_ai_assistant）。', 'err');
        }
        if (!client || !selectedParent || !converted) return setStatus('请先连接站点并选择目标父栏目。', 'warn');
        $('mb-btn-ai').disabled = true;
        clearAiDiff();
        setStatus('AI 正在阅读全文并生成标题/摘要/标签…');
        try {
            const tplKey = $('mb-ai-tpl').value || '';
            const existingTags = $('mb-tags').value
                .split(/[,，、;；]+/)
                .map((x) => x.trim())
                .filter(Boolean);
            const res = await client.aiSuggest({
                typeKey: currentTypeKey,
                parentId: selectedParent.id,
                sourceName: `${articleTarget.matchedRuleId || 'web'}.md`,
                markdown: converted.markdown,
                existingTitle: $('mb-title').value.trim(),
                existingTags,
                allowNewTags: $('mb-allow-new-tags').checked,
                templateKey: tplKey,
                userInstruction: $('mb-ai-inst').value.trim(),
            });
            const s = res.suggestions || {};
            const warnings = Array.isArray(res.warnings) ? res.warnings.filter(Boolean) : [];
            const autoFilled = [];
            const pendingConfirm = [];
            const summaryProposed = String(s.summary || '').trim();
            const summaryMissing = !summaryProposed;

            const applyOrQueue = (key, label, inputEl, proposedVal, allowMergeTags = false) => {
                const nextVal = String(proposedVal || '').trim();
                if (!nextVal) return;
                const curVal = String(inputEl.value || '').trim();
                if (!curVal) {
                    inputEl.value = nextVal;
                    autoFilled.push(label);
                } else if (curVal !== nextVal) {
                    pendingConfirm.push({ key, label, inputEl, prevVal: curVal, nextVal, allowMergeTags });
                }
            };

            applyOrQueue('title', '标题', $('mb-title'), s.title, false);
            applyOrQueue('summary', '简介/摘要', $('mb-summary'), summaryProposed, false);
            if (Array.isArray(s.tags) && s.tags.length) {
                applyOrQueue('tags', '标签', $('mb-tags'), s.tags.join(', '), true);
            }
            updateSummaryCounter();

            if (autoFilled.length > 0) resetPrepared();

            // 对非空字段展示逐项确认条，必须由用户主动点「采用覆盖」或「合并」才会改动原值（并支持一键撤销）
            const diffBox = $('mb-ai-diff');
            diffBox.replaceChildren();
            if (summaryMissing) {
                const warnCard = document.createElement('div');
                warnCard.className = 'mb-ai-diff-item';
                const warnHead = document.createElement('div');
                warnHead.className = 'mb-ai-diff-head';
                const warnLbl = document.createElement('span');
                warnLbl.className = 'mb-ai-diff-label';
                warnLbl.textContent = 'AI 未生成简介/摘要';
                warnHead.appendChild(warnLbl);

                const warnBtns = document.createElement('div');
                warnBtns.className = 'mb-ai-diff-btns';
                if (!$('mb-summary').value.trim() && converted.introGuess) {
                    const btnUseGuess = document.createElement('button');
                    btnUseGuess.type = 'button';
                    btnUseGuess.className = 'mb-btn mb-btn-sm';
                    btnUseGuess.textContent = '填入原文首段参考';
                    btnUseGuess.addEventListener('click', () => {
                        $('mb-summary').value = converted.introGuess;
                        updateSummaryCounter();
                        resetPrepared();
                        warnLbl.textContent = '已填入原文首段参考（非 AI 生成，可继续编辑）';
                        btnUseGuess.classList.add('hidden');
                    });
                    warnBtns.appendChild(btnUseGuess);
                }
                const btnCloseWarn = document.createElement('button');
                btnCloseWarn.type = 'button';
                btnCloseWarn.className = 'mb-btn mb-btn-sm';
                btnCloseWarn.textContent = '知道了';
                btnCloseWarn.addEventListener('click', () => {
                    warnCard.remove();
                    if (!diffBox.children.length) diffBox.classList.add('hidden');
                });
                warnBtns.appendChild(btnCloseWarn);
                warnHead.appendChild(warnBtns);

                const warnVal = document.createElement('div');
                warnVal.className = 'mb-ai-diff-val';
                warnVal.textContent = warnings.length
                    ? `原因：${warnings.join('；')}`
                    : '服务端未返回可用简介（博客简介要求外部 AI 完整生成，不会本地截断）。请确认后台 AI 渠道已启用，或稍后重试/手动填写。';
                warnCard.appendChild(warnHead);
                warnCard.appendChild(warnVal);
                diffBox.appendChild(warnCard);
            }
            if (pendingConfirm.length > 0) {
                for (const item of pendingConfirm) {
                    const card = document.createElement('div');
                    card.className = 'mb-ai-diff-item';

                    const head = document.createElement('div');
                    head.className = 'mb-ai-diff-head';
                    const lbl = document.createElement('span');
                    lbl.className = 'mb-ai-diff-label';
                    lbl.textContent = `AI 建议${item.label}（未覆盖原值）`;
                    const btns = document.createElement('div');
                    btns.className = 'mb-ai-diff-btns';

                    const btnAdopt = document.createElement('button');
                    btnAdopt.type = 'button';
                    btnAdopt.className = 'mb-btn mb-btn-sm mb-btn-primary';
                    btnAdopt.textContent = '采用覆盖';

                    const btnUndo = document.createElement('button');
                    btnUndo.type = 'button';
                    btnUndo.className = 'mb-btn mb-btn-sm hidden';
                    btnUndo.textContent = '恢复原值';

                    const btnDismiss = document.createElement('button');
                    btnDismiss.type = 'button';
                    btnDismiss.className = 'mb-btn mb-btn-sm';
                    btnDismiss.textContent = '忽略';

                    btnAdopt.addEventListener('click', () => {
                        item.prevVal = item.inputEl.value;
                        item.inputEl.value = item.nextVal;
                        if (item.key === 'summary') updateSummaryCounter();
                        resetPrepared();
                        lbl.textContent = `已采用 AI ${item.label}`;
                        btnAdopt.classList.add('hidden');
                        btnUndo.classList.remove('hidden');
                    });
                    btnUndo.addEventListener('click', () => {
                        item.inputEl.value = item.prevVal;
                        if (item.key === 'summary') updateSummaryCounter();
                        resetPrepared();
                        lbl.textContent = `已恢复原${item.label}`;
                        btnUndo.classList.add('hidden');
                        btnAdopt.classList.remove('hidden');
                    });
                    btnDismiss.addEventListener('click', () => {
                        card.remove();
                        if (!diffBox.children.length) diffBox.classList.add('hidden');
                    });

                    btns.appendChild(btnAdopt);
                    if (item.allowMergeTags) {
                        const btnMerge = document.createElement('button');
                        btnMerge.type = 'button';
                        btnMerge.className = 'mb-btn mb-btn-sm';
                        btnMerge.textContent = '追加合并';
                        btnMerge.addEventListener('click', () => {
                            item.prevVal = item.inputEl.value;
                            const existingList = item.prevVal.split(/[,，、;；]+/).map((x) => x.trim()).filter(Boolean);
                            const seen = new Set(existingList.map((x) => x.toLowerCase()));
                            const merged = [...existingList];
                            for (const t of item.nextVal.split(/[,，、;；]+/).map((x) => x.trim()).filter(Boolean)) {
                                if (!seen.has(t.toLowerCase())) {
                                    seen.add(t.toLowerCase());
                                    merged.push(t);
                                }
                            }
                            item.inputEl.value = merged.join(', ');
                            resetPrepared();
                            lbl.textContent = '已合并 AI 标签';
                            btnMerge.classList.add('hidden');
                            btnUndo.classList.remove('hidden');
                        });
                        btns.appendChild(btnMerge);
                    }
                    btns.appendChild(btnUndo);
                    btns.appendChild(btnDismiss);
                    head.appendChild(lbl);
                    head.appendChild(btns);

                    const valEl = document.createElement('div');
                    valEl.className = 'mb-ai-diff-val';
                    valEl.textContent = item.nextVal;

                    card.appendChild(head);
                    card.appendChild(valEl);
                    diffBox.appendChild(card);
                }
            }
            if (diffBox.children.length > 0) {
                diffBox.classList.remove('hidden');
            }

            const warnText = warnings.length ? ` | 告警: ${warnings.join('；')}` : '';
            $('mb-ai-note').textContent = `已完成 · 来源: ${res.source} · 模板: ${res.template_key || '默认'} (v${res.template_version || 1})${warnText}`;
            const summaryParts = [];
            if (autoFilled.length) summaryParts.push(`已自动填充空字段：${autoFilled.join('、')}`);
            if (pendingConfirm.length) summaryParts.push(`${pendingConfirm.map((x) => x.label).join('、')}已有内容未覆盖，可在上方确认是否采用`);
            if (summaryMissing) {
                const reason = warnings[0] || '外部 AI 未返回可用简介，请重试或手写';
                summaryParts.push(`简介未生成（${reason}）`);
                setStatus(`${summaryParts.join('；')}。`, 'warn');
            } else {
                setStatus(summaryParts.length ? `${summaryParts.join('；')}。` : 'AI 建议与当前内容一致。', 'ok');
            }
        } catch (err) {
            setStatus(`AI 生成失败：${err.message}`, 'err');
        } finally {
            syncAiButtonState();
        }
    });

    $('mb-btn-preflight').addEventListener('click', async () => {
        if (!client || !selectedParent || !articleTarget) return setStatus('请先连接站点并选择目标父栏目。', 'warn');
        resetPrepared();
        $('mb-btn-preflight').disabled = true;
        try {
            const fetchImgEnabled = $('mb-fetch-img').checked;
            converted = convertTargetToMarkdown(
                articleTarget,
                buildConversionOptions(fetchImgEnabled, {
                    maxImages: Number(catalogLimits.max_assets_per_job || 50),
                })
            );
            let readyAssets = [];
            let failedMap = {};
            let imgWarnings = [];
            if (fetchImgEnabled && converted.images.length > 0) {
                setProgress(5, true);
                const dl = await downloadRemoteImagesForImport(converted.images, {
                    refererUrl: articleTarget.sourceUrl,
                    maxImageBytes: Number(catalogLimits.max_image_bytes || 10 * 1024 * 1024),
                    onProgress: (i, n, fname) => {
                        setProgress(Math.round((i / n) * 80), true);
                        setStatus(`正在抓取防盗链图片 (${i}/${n})：${fname}`);
                    },
                });
                readyAssets = dl.readyAssets;
                failedMap = dl.failedMap;
                imgWarnings = dl.warnings;
            }
            const finalMarkdown = revertFailedImagesInMarkdown(converted.markdown, failedMap);
            const manifest = readyAssets.map(({ asset_key, media_type, filename, size, sha256 }) => ({
                asset_key,
                media_type,
                filename,
                size,
                sha256,
            }));
            const edits = collectEdits();
            const sourceName = `${articleTarget.matchedRuleId || 'web'}-${Date.now()}.md`;

            setProgress(90, true);
            setStatus('正在向服务端提交预检校验…');
            const pre = await client.preflight({
                typeKey: currentTypeKey,
                parentId: selectedParent.id,
                sourceName,
                markdown: finalMarkdown,
                assets: manifest,
                edits,
            });
            setProgress(100, true);

            const errs = pre.errors || [];
            const blockers = pre.publish_blockers || [];
            const warns = [...imgWarnings, ...(pre.warnings || []).map((w) => w.message)];
            if (blockers.length > 0) {
                $('mb-extra-warn').classList.remove('hidden');
                $('mb-extra-details').open = true;
            }
            if (errs.length > 0 || !pre.plan_token) {
                setStatus(`预检未通过：${errs.map((e) => e.message).join('；')}`, 'err');
                return;
            }
            preparedState = {
                planToken: pre.plan_token,
                typeKey: currentTypeKey,
                parentId: selectedParent.id,
                sourceName,
                markdown: finalMarkdown,
                assets: readyAssets,
                manifest,
                edits,
                idempotencyKey: `webimp-${uuidV4()}`,
            };
            $('mb-btn-commit').disabled = false;
            const noteParts = [`图片就绪 ${readyAssets.length} 张`];
            if (Object.keys(failedMap).length) noteParts.push(`${Object.keys(failedMap).length} 张失败已保留外链`);
            if (blockers.length) noteParts.push(`发布前补齐 ${blockers.length} 项（可先存草稿）`);
            if (warns.length) noteParts.push(warns[0]);
            setStatus(`预检通过：${noteParts.join('；')}。点击「2) 创建草稿」提交。`, blockers.length ? 'warn' : 'ok');
        } catch (err) {
            setProgress(0, false);
            setStatus(`预检失败：${err.message}`, 'err');
        } finally {
            $('mb-btn-preflight').disabled = false;
        }
    });

    $('mb-btn-commit').addEventListener('click', async () => {
        if (!client || !preparedState) return setStatus('请先完成预检。', 'warn');
        const active = preparedState;
        $('mb-btn-commit').disabled = true;
        $('mb-btn-preflight').disabled = true;
        try {
            setProgress(10, true);
            setStatus('正在创建导入作业…');
            const job = await client.createJob({
                planToken: active.planToken,
                typeKey: active.typeKey,
                parentId: active.parentId,
                sourceName: active.sourceName,
                markdown: active.markdown,
                assets: active.manifest,
                edits: active.edits,
                idempotencyKey: active.idempotencyKey,
            });
            const uploadedSet = new Set((job.assets || []).filter((a) => a.uploaded).map((a) => a.asset_key));
            const total = active.assets.length;
            for (let i = 0; i < total; i += 1) {
                const asset = active.assets[i];
                if (!uploadedSet.has(asset.asset_key)) {
                    setStatus(`正在分片上传媒体 (${i + 1}/${total})：${asset.filename}`);
                    await client.uploadAsset(job.job_id, asset, (ci, ct) => {
                        if (ct > 1) {
                            setStatus(`正在分片上传媒体 (${i + 1}/${total} · 分片 ${ci}/${ct})：${asset.filename}`);
                        }
                    });
                }
                setProgress(15 + Math.round(((i + 1) / Math.max(total, 1)) * 70), true);
            }
            setStatus('媒体已就绪，正在创建未发布草稿…');
            setProgress(92, true);
            const res = await client.commitJob(job.job_id);
            setProgress(100, true);
            const editHref = client.adminEditUrl(res.edit_url);
            $('mb-btn-commit').classList.add('hidden');
            $('mb-btn-open-admin').href = editHref;
            $('mb-btn-open-admin').classList.remove('hidden');
            setStatus(`未发布草稿已创建（Page #${res.page_id} · Rev #${res.revision_id}），请前往后台校对发布。`, 'ok');
        } catch (err) {
            $('mb-btn-commit').disabled = false;
            setStatus(`创建草稿失败：${err.message}`, 'err');
        } finally {
            $('mb-btn-preflight').disabled = false;
        }
    });
}

// ===== tools/userscript/src/core/main.js =====
// 入口引导与启动错误边界
(function bootstrapMyblogImporter() {
    'use strict';
    try {
        mountUserscriptUI();
    } catch (err) {
        console.error('[myblog-userscript] bootstrap failed:', err);
        const notice = document.createElement('div');
        notice.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:2147483647;max-width:380px;padding:10px 14px;border:1px solid #b91c1c;border-radius:8px;background:#fff1f2;color:#881337;font:13px/1.5 system-ui,sans-serif;';
        notice.textContent = `myblog 导入脚本启动异常：${String(err && err.message ? err.message : err).slice(0, 180)}`;
        (document.body || document.documentElement).appendChild(notice);
    }
})();

})();
