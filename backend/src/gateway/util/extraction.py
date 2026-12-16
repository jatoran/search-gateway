"""
Content extraction utilities for Search Gateway.

Provides unified interface for:
- Article extraction (trafilatura, readability)
- HTML → Markdown conversion
- PDF text/table extraction
- Language/date detection
"""

from typing import Any, Dict, List, Optional, Tuple
import logging
import io

from gateway.util.streamed_html import resolve_streamed_html

# Article extraction
try:
    import trafilatura
    from trafilatura.settings import use_config
    TRAFILATURA_AVAILABLE = True
except ImportError:
    TRAFILATURA_AVAILABLE = False
    trafilatura = None

try:
    from readability import Document as ReadabilityDocument
    READABILITY_AVAILABLE = True
except ImportError:
    READABILITY_AVAILABLE = False
    ReadabilityDocument = None

# HTML → Markdown
try:
    import html2text
    HTML2TEXT_AVAILABLE = True
except ImportError:
    HTML2TEXT_AVAILABLE = False
    html2text = None

try:
    from markdownify import markdownify as md_convert
    MARKDOWNIFY_AVAILABLE = True
except ImportError:
    MARKDOWNIFY_AVAILABLE = False
    md_convert = None

# PDF extraction
try:
    import pdfplumber
    PDFPLUMBER_AVAILABLE = True
except ImportError:
    PDFPLUMBER_AVAILABLE = False
    pdfplumber = None

try:
    import fitz  # PyMuPDF
    PYMUPDF_AVAILABLE = True
except ImportError:
    PYMUPDF_AVAILABLE = False
    fitz = None

# Utilities
try:
    import dateparser
    DATEPARSER_AVAILABLE = True
except ImportError:
    DATEPARSER_AVAILABLE = False
    dateparser = None

try:
    import htmldate
    HTMLDATE_AVAILABLE = True
except ImportError:
    HTMLDATE_AVAILABLE = False
    htmldate = None

try:
    from langdetect import detect as detect_language_impl
    LANGDETECT_AVAILABLE = True
except ImportError:
    LANGDETECT_AVAILABLE = False
    detect_language_impl = None

try:
    from url_normalize import url_normalize
    URL_NORMALIZE_AVAILABLE = True
except ImportError:
    URL_NORMALIZE_AVAILABLE = False
    url_normalize = None


logger = logging.getLogger(__name__)


class ExtractionResult:
    """Result of content extraction."""
    
    def __init__(
        self,
        title: Optional[str] = None,
        content: str = "",
        content_markdown: Optional[str] = None,
        author: Optional[str] = None,
        date: Optional[str] = None,
        language: Optional[str] = None,
        description: Optional[str] = None,
        source_url: Optional[str] = None,
        extractor: str = "unknown",
        metadata: Optional[Dict[str, Any]] = None,
    ):
        self.title = title
        self.content = content
        self.content_markdown = content_markdown
        self.author = author
        self.date = date
        self.language = language
        self.description = description
        self.source_url = source_url
        self.extractor = extractor
        self.metadata = metadata or {}
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "title": self.title,
            "content": self.content,
            "content_markdown": self.content_markdown,
            "author": self.author,
            "date": self.date,
            "language": self.language,
            "description": self.description,
            "source_url": self.source_url,
            "extractor": self.extractor,
            "metadata": self.metadata,
        }


class PDFExtractionResult:
    """Result of PDF extraction."""
    
    def __init__(
        self,
        text: str = "",
        pages: int = 0,
        tables: Optional[List[List[List[str]]]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        extractor: str = "unknown",
    ):
        self.text = text
        self.pages = pages
        self.tables = tables or []
        self.metadata = metadata or {}
        self.extractor = extractor
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "text": self.text,
            "pages": self.pages,
            "tables": self.tables,
            "metadata": self.metadata,
            "extractor": self.extractor,
        }


class ContentExtractor:
    """
    Unified content extraction with fallback chains.
    
    Article extraction: trafilatura → readability → raw
    Markdown conversion: markdownify → html2text
    PDF extraction: pdfplumber → PyMuPDF
    """
    
    def __init__(self):
        # Configure trafilatura for quality
        if TRAFILATURA_AVAILABLE:
            self._traf_config = use_config()
            self._traf_config.set("DEFAULT", "EXTRACTION_TIMEOUT", "30")
    
    def extract_article(
        self,
        html: str,
        url: Optional[str] = None,
        include_images: bool = False,
        output_format: str = "text",  # text, markdown, json
    ) -> ExtractionResult:
        """
        Extract article content from HTML.
        
        Uses trafilatura as primary extractor, falls back to readability.
        
        Args:
            html: Raw HTML content
            url: Source URL (helps with relative link resolution)
            include_images: Include image references
            output_format: text, markdown, or json
            
        Returns:
            ExtractionResult with extracted content
        """
        result = ExtractionResult(source_url=url)
        # A page streamed by React arrives with its content out of order; put it where a browser would.
        html, _ = resolve_streamed_html(html)

        # Try trafilatura first (best quality)
        if TRAFILATURA_AVAILABLE:
            try:
                traf_format = "markdown" if output_format == "markdown" else None
                extracted = trafilatura.extract(
                    html,
                    url=url,
                    include_images=include_images,
                    include_links=True,
                    output_format=traf_format,
                    config=self._traf_config,
                )
                
                if extracted and len(extracted) > 50:
                    # Get metadata
                    metadata = trafilatura.extract(
                        html, 
                        url=url, 
                        output_format="json",
                        config=self._traf_config,
                    )
                    
                    if metadata:
                        import json
                        try:
                            meta_dict = json.loads(metadata)
                            result.title = meta_dict.get("title")
                            result.author = meta_dict.get("author")
                            result.date = meta_dict.get("date")
                            result.description = meta_dict.get("description")
                        except:
                            pass
                    
                    if output_format == "markdown":
                        result.content_markdown = extracted
                        result.content = self._markdown_to_text(extracted)
                    else:
                        result.content = extracted
                    
                    result.extractor = "trafilatura"
                    logger.debug(f"Trafilatura extracted {len(result.content)} chars")
                    return result
                    
            except Exception as e:
                logger.debug(f"Trafilatura extraction failed: {e}")
        
        # Fallback to readability
        if READABILITY_AVAILABLE:
            try:
                doc = ReadabilityDocument(html)
                result.title = doc.title()
                html_content = doc.summary()
                
                # Convert to text or markdown
                if output_format == "markdown":
                    result.content_markdown = self.html_to_markdown(html_content)
                    result.content = self._markdown_to_text(result.content_markdown)
                else:
                    result.content = self._html_to_text(html_content)
                
                result.extractor = "readability"
                logger.debug(f"Readability extracted {len(result.content)} chars")
                return result
                
            except Exception as e:
                logger.debug(f"Readability extraction failed: {e}")
        
        # Last resort: basic HTML text extraction
        result.content = self._html_to_text(html)
        result.extractor = "basic"
        return result
    
    def html_to_markdown(self, html: str, drop_chrome: bool = True) -> str:
        """
        Convert HTML to clean Markdown.

        Uses markdownify (better tables) with html2text fallback. ``drop_chrome`` removes nav, header and footer
        elements as well; some sites put their main content inside them, so callers can keep them.
        """
        # Aggressively clean HTML FIRST to remove scripts, styles, and data
        from bs4 import BeautifulSoup
        try:
            soup = BeautifulSoup(html, "html.parser")

            # Remove all script, style (and unless kept, nav, footer, header) tags
            chrome = ["nav", "footer", "header"] if drop_chrome else []
            for tag in soup(["script", "style", "noscript", *chrome]):
                tag.decompose()
            
            # Remove inline style attributes
            for tag in soup.find_all(True):
                if tag.has_attr('style'):
                    del tag['style']
                # Remove data-* attributes that contain serialized state
                attrs_to_remove = [attr for attr in tag.attrs if attr.startswith('data-')]
                for attr in attrs_to_remove:
                    del tag[attr]
            
            # Convert back to string for markdown conversion
            cleaned_html = str(soup)
        except Exception as e:
            logger.debug(f"HTML pre-cleaning failed: {e}")
            cleaned_html = html
        
        # Try markdownify first (handles tables better)
        if MARKDOWNIFY_AVAILABLE:
            try:
                return md_convert(
                    cleaned_html,
                    heading_style="ATX",
                    bullets="-",
                    strip=["script", "style"],
                )
            except Exception as e:
                logger.debug(f"Markdownify failed: {e}")
        
        # Fallback to html2text
        if HTML2TEXT_AVAILABLE:
            try:
                h = html2text.HTML2Text()
                h.ignore_links = False
                h.ignore_images = False
                h.body_width = 0  # No wrapping
                return h.handle(cleaned_html)
            except Exception as e:
                logger.debug(f"html2text failed: {e}")
        
        # Raw fallback
        return self._html_to_text(cleaned_html)
    
    def extract_pdf(
        self,
        pdf_source: bytes | str | io.BytesIO,
        extract_tables: bool = True,
        max_pages: Optional[int] = None,
    ) -> PDFExtractionResult:
        """
        Extract text and tables from PDF.
        
        Uses pdfplumber for tables, PyMuPDF for fast text.
        
        Args:
            pdf_source: PDF bytes, file path, or BytesIO
            extract_tables: Also extract tables
            max_pages: Limit pages to process
            
        Returns:
            PDFExtractionResult with text and tables
        """
        result = PDFExtractionResult()
        
        # Convert to BytesIO if needed
        if isinstance(pdf_source, bytes):
            pdf_source = io.BytesIO(pdf_source)
        
        # Try pdfplumber (better for tables)
        if PDFPLUMBER_AVAILABLE and extract_tables:
            try:
                with pdfplumber.open(pdf_source) as pdf:
                    result.pages = len(pdf.pages)
                    texts = []
                    tables = []
                    
                    pages_to_process = pdf.pages[:max_pages] if max_pages else pdf.pages
                    
                    for page in pages_to_process:
                        text = page.extract_text()
                        if text:
                            texts.append(text)
                        
                        if extract_tables:
                            page_tables = page.extract_tables()
                            if page_tables:
                                tables.extend(page_tables)
                    
                    result.text = "\n\n".join(texts)
                    result.tables = tables
                    result.extractor = "pdfplumber"
                    
                    # Get metadata
                    result.metadata = pdf.metadata or {}
                    
                    return result
                    
            except Exception as e:
                logger.debug(f"pdfplumber failed: {e}")
                # Reset source for fallback
                if hasattr(pdf_source, 'seek'):
                    pdf_source.seek(0)
        
        # Fallback to PyMuPDF (faster, no tables)
        if PYMUPDF_AVAILABLE:
            try:
                if isinstance(pdf_source, io.BytesIO):
                    doc = fitz.open(stream=pdf_source.read(), filetype="pdf")
                else:
                    doc = fitz.open(pdf_source)
                
                result.pages = len(doc)
                texts = []
                
                pages_to_process = range(min(max_pages, len(doc))) if max_pages else range(len(doc))
                
                for page_num in pages_to_process:
                    page = doc[page_num]
                    texts.append(page.get_text())
                
                result.text = "\n\n".join(texts)
                result.metadata = doc.metadata or {}
                result.extractor = "pymupdf"
                doc.close()
                
                return result
                
            except Exception as e:
                logger.debug(f"PyMuPDF failed: {e}")
        
        result.extractor = "none"
        return result
    
    def detect_language(self, text: str) -> Optional[str]:
        """
        Detect language of text.
        
        Returns ISO 639-1 language code (e.g., 'en', 'es').
        """
        if not LANGDETECT_AVAILABLE:
            return None
        
        try:
            # Need sufficient text for detection
            if len(text) < 20:
                return None
            return detect_language_impl(text[:1000])
        except Exception:
            return None
    
    def extract_date(self, html: str, url: Optional[str] = None) -> Optional[str]:
        """
        Extract publication date from HTML.
        
        Returns ISO format date string.
        """
        if not HTMLDATE_AVAILABLE:
            return None
        
        try:
            return htmldate.find_date(html, url=url, outputformat="%Y-%m-%d")
        except Exception:
            return None
    
    def parse_date(self, date_string: str) -> Optional[str]:
        """
        Parse natural language date to ISO format.
        
        Handles: "yesterday", "2 days ago", "Dec 14, 2024", etc.
        """
        if not DATEPARSER_AVAILABLE:
            return None
        
        try:
            parsed = dateparser.parse(date_string)
            return parsed.strftime("%Y-%m-%d") if parsed else None
        except Exception:
            return None
    
    def normalize_url(self, url: str) -> str:
        """
        Normalize URL for deduplication.
        
        Handles trailing slashes, default ports, case normalization.
        """
        if URL_NORMALIZE_AVAILABLE:
            try:
                return url_normalize(url)
            except Exception:
                pass
        return url
    
    def _html_to_text(self, html: str) -> str:
        """Basic HTML to text conversion."""
        from bs4 import BeautifulSoup
        try:
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup(["script", "style", "nav", "footer", "header"]):
                tag.decompose()
            return soup.get_text("\n", strip=True)
        except Exception:
            return html
    
    def _markdown_to_text(self, markdown: str) -> str:
        """Strip markdown formatting to plain text."""
        import re
        # Remove headers
        text = re.sub(r'^#+\s*', '', markdown, flags=re.MULTILINE)
        # Remove bold/italic
        text = re.sub(r'\*\*(.+?)\*\*', r'\1', text)
        text = re.sub(r'\*(.+?)\*', r'\1', text)
        # Remove links but keep text
        text = re.sub(r'\[(.+?)\]\(.+?\)', r'\1', text)
        # Remove images
        text = re.sub(r'!\[.*?\]\(.+?\)', '', text)
        return text.strip()


# Singleton instance
_extractor: Optional[ContentExtractor] = None


def get_extractor() -> ContentExtractor:
    """Get or create singleton ContentExtractor."""
    global _extractor
    if _extractor is None:
        _extractor = ContentExtractor()
    return _extractor


# Convenience functions
def extract_article(html: str, url: Optional[str] = None, output_format: str = "text") -> ExtractionResult:
    """Extract article from HTML."""
    return get_extractor().extract_article(html, url, output_format=output_format)


def html_to_markdown(html: str, drop_chrome: bool = True) -> str:
    """Convert HTML to Markdown."""
    return get_extractor().html_to_markdown(html, drop_chrome=drop_chrome)


def extract_pdf(pdf_source: bytes | str | io.BytesIO, extract_tables: bool = True) -> PDFExtractionResult:
    """Extract text from PDF."""
    return get_extractor().extract_pdf(pdf_source, extract_tables)


def detect_language(text: str) -> Optional[str]:
    """Detect text language."""
    return get_extractor().detect_language(text)
