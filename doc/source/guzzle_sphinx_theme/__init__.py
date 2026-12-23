"""Sphinx Guzzle theme."""

import os
import xml.etree.ElementTree as ET

from docutils import nodes
from sphinx.locale import _, admonitionlabels
from sphinx.writers.html import HTMLTranslator as SphinxHTMLTranslator

from pygments.style import Style
from pygments.token import Keyword, Name, Comment, String, Error, \
     Number, Operator, Generic, Whitespace, Punctuation, Other, Literal


def setup(app):
    """Setup connects events to the sitemap builder"""
    app.connect('html-page-context', add_html_link)
    app.connect('build-finished', create_sitemap)
    app.sitemap_links = []
    app.set_translator('html', HTMLTranslator)
    return {
        'parallel_read_safe': True,
        'parallel_write_safe': True,
    }


def add_html_link(app, pagename, templatename, context, doctree):
    """As each page is built, collect page names for the sitemap"""
    base_url = app.config['html_theme_options'].get('base_url', '')
    if base_url:
        app.sitemap_links.append(base_url + pagename + ".html")


def _get_sitemap_links(app):
    """Returns the sitemap links, including pages written by parallel workers

    With parallel writes (``sphinx-build -j``), source documents are written
    in worker processes, so their ``html-page-context`` events never reach
    ``app.sitemap_links`` in the main process. Only pages written by the main
    process (e.g. genindex, search, 404) are collected there, so fill in the
    rest from the environment's list of documents.

    Links are ordered the way a serial build writes pages: source documents
    in sorted order, followed by any additional pages.
    """
    base_url = app.config['html_theme_options'].get('base_url', '')
    links = [
        base_url + docname + ".html" for docname in sorted(app.env.found_docs)
    ]
    seen = set(links)
    for link in app.sitemap_links:
        if link not in seen:
            links.append(link)
            seen.add(link)
    return links


def create_sitemap(app, exception):
    """Generates the sitemap.xml from the collected HTML page links"""
    if (not app.config['html_theme_options'].get('base_url', '') or
           exception is not None):
        return
    sitemap_links = _get_sitemap_links(app)
    if not sitemap_links:
        return

    filename = app.outdir + "/sitemap.xml"
    print("Generating sitemap.xml in %s" % filename)

    root = ET.Element("urlset")
    root.set("xmlns", "http://www.sitemaps.org/schemas/sitemap/0.9")

    for link in sitemap_links:
        url = ET.SubElement(root, "url")
        ET.SubElement(url, "loc").text = link

    ET.ElementTree(root).write(filename)


def html_theme_path():
    return [os.path.dirname(os.path.abspath(__file__))]


class HTMLTranslator(SphinxHTMLTranslator):
    def visit_title(self, node):
        start = len(self.body)
        super().visit_title(node)
        if self._has_heading_permalink(node):
            # Wrap the heading so the permalink can be placed after it
            # rather than inside it. A permalink inside heading markup
            # becomes part of the heading for screen readers.
            # A table-of-contents backlink closes just before its heading.
            close_heading = self.context[-1].removeprefix('</a>')
            level = close_heading.strip()[2:-1]
            self.body.insert(
                start,
                f'<div class="heading-wrapper heading-wrapper-{level}">',
            )

    def depart_title(self, node):
        if not self._has_heading_permalink(node):
            super().depart_title(node)
            return
        self.body.append(self.context.pop().rstrip('\n'))
        self.add_permalink_ref(node.parent, _('Permalink to this heading'))
        self.body.append('</div>\n')

    def _has_heading_permalink(self, node):
        return (
            isinstance(node.parent, nodes.section)
            and self.config.html_permalinks
            and self.builder.add_permalinks
            and bool(node.parent.get('ids'))
            and self.context[-1].startswith(('</h', '</a></h'))
        )

    def add_permalink_ref(self, node, title):
        """Gives each permalink an accessible name naming its target

        The default permalink is announced by its icon (e.g. "pilcrow"),
        which does not describe where the link goes.
        """
        if not (
            node['ids']
            and self.config.html_permalinks
            and self.builder.add_permalinks
        ):
            return
        target_title = node.next_node(nodes.title)
        if target_title is not None:
            title = f'{title}: {target_title.astext()}'
        label = self.attval(title)
        self.body.append(
            f'<a class="headerlink" href="#{node["ids"][0]}" '
            f'title="{label}" aria-label="{label}">'
            f'<span aria-hidden="true">'
            f'{self.config.html_permalinks_icon}</span></a>'
        )

    def visit_admonition(self, node, name=''):
        """Uses the h3 tag for admonition titles instead of the p tag"""
        self.body.append(self.starttag(
            node, 'div', CLASS=('admonition ' + name)))
        if name:
            title = (
                f"<h3 class='admonition-title'>"
                f"{admonitionlabels[name]}</h3>"
            )
            self.body.append(title)
        self.set_first_last(node)


class GuzzleStyle(Style):
    background_color = "#f8f8f8"
    default_style = ""

    styles = {
        # No corresponding class for the following:
        #Text:                     "", # class:  ''
        Whitespace:                "underline #f8f8f8",      # class: 'w'
        Error:                     "#a40000 border:#ef2929", # class: 'err'
        Other:                     "#000000",                # class 'x'

        Comment:                   "italic #8f5902", # class: 'c'
        Comment.Preproc:           "noitalic",       # class: 'cp'

        Keyword:                   "bold #004461",   # class: 'k'
        Keyword.Constant:          "bold #004461",   # class: 'kc'
        Keyword.Declaration:       "bold #004461",   # class: 'kd'
        Keyword.Namespace:         "bold #004461",   # class: 'kn'
        Keyword.Pseudo:            "bold #004461",   # class: 'kp'
        Keyword.Reserved:          "bold #004461",   # class: 'kr'
        Keyword.Type:              "bold #004461",   # class: 'kt'

        Operator:                  "#582800",   # class: 'o'
        Operator.Word:             "bold #004461",   # class: 'ow' - like keywords

        Punctuation:               "bold #000000",   # class: 'p'

        # because special names such as Name.Class, Name.Function, etc.
        # are not recognized as such later in the parsing, we choose them
        # to look the same as ordinary variables.
        Name:                      "#000000",        # class: 'n'
        Name.Attribute:            "#006EC4",        # class: 'na' - to be revised
        Name.Builtin:              "#004461",        # class: 'nb'
        Name.Builtin.Pseudo:       "#3465a4",        # class: 'bp'
        Name.Class:                "#000000",        # class: 'nc' - to be revised
        Name.Constant:             "#000000",        # class: 'no' - to be revised
        Name.Decorator:            "#888",           # class: 'nd' - to be revised
        Name.Entity:               "#ce5c00",        # class: 'ni'
        Name.Exception:            "bold #cc0000",   # class: 'ne'
        Name.Function:             "#000000",        # class: 'nf'
        Name.Property:             "#000000",        # class: 'py'
        Name.Label:                "#f57900",        # class: 'nl'
        Name.Namespace:            "#000000",        # class: 'nn' - to be revised
        Name.Other:                "#000000",        # class: 'nx'
        Name.Tag:                  "bold #004461",   # class: 'nt' - like a keyword
        Name.Variable:             "#000000",        # class: 'nv' - to be revised
        Name.Variable.Class:       "#000000",        # class: 'vc' - to be revised
        Name.Variable.Global:      "#000000",        # class: 'vg' - to be revised
        Name.Variable.Instance:    "#000000",        # class: 'vi' - to be revised

        Number:                    "#990000",        # class: 'm'

        Literal:                   "#000000",        # class: 'l'
        Literal.Date:              "#000000",        # class: 'ld'

        String:                    "#4e9a06",        # class: 's'
        String.Backtick:           "#4e9a06",        # class: 'sb'
        String.Char:               "#4e9a06",        # class: 'sc'
        String.Doc:                "italic #8f5902", # class: 'sd' - like a comment
        String.Double:             "#4e9a06",        # class: 's2'
        String.Escape:             "#4e9a06",        # class: 'se'
        String.Heredoc:            "#4e9a06",        # class: 'sh'
        String.Interpol:           "#4e9a06",        # class: 'si'
        String.Other:              "#4e9a06",        # class: 'sx'
        String.Regex:              "#4e9a06",        # class: 'sr'
        String.Single:             "#4e9a06",        # class: 's1'
        String.Symbol:             "#4e9a06",        # class: 'ss'

        Generic:                   "#000000",        # class: 'g'
        Generic.Deleted:           "#a40000",        # class: 'gd'
        Generic.Emph:              "italic #000000", # class: 'ge'
        Generic.Error:             "#ef2929",        # class: 'gr'
        Generic.Heading:           "bold #000080",   # class: 'gh'
        Generic.Inserted:          "#00A000",        # class: 'gi'
        Generic.Output:            "#888",           # class: 'go'
        Generic.Prompt:            "#745334",        # class: 'gp'
        Generic.Strong:            "bold #000000",   # class: 'gs'
        Generic.Subheading:        "bold #800080",   # class: 'gu'
        Generic.Traceback:         "bold #a40000",   # class: 'gt'
    }
