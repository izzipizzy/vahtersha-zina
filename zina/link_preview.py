"""Per-post preview choices. Callback data contains indices, never URLs."""

from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from aiogram.types import LinkPreviewOptions, Message

PAGE = 6


def links(post: Message) -> tuple[str, ...]:
    if not post.text:
        return ()
    urls = {}
    for entity in post.entities or ():
        if entity.type == 'text_link':
            value = entity.url
        elif entity.type == 'url':
            value = entity.extract_from(post.text)
        else:
            continue
        if not value:
            continue
        url = value if '://' in value else 'https://' + value
        try:
            parts = urlsplit(url)
            if parts.scheme in ('http', 'https') and parts.hostname and not parts.username:
                urls[url] = None
        except ValueError:
            continue
    return tuple(urls)


@dataclass(frozen=True)
class Choice:
    mode: str = 'keep'
    index: int = 0
    size: str = 'auto'
    above: bool = False
    page: int = 0

    @classmethod
    def original(cls, post, urls):
        opts = post.link_preview_options
        if not opts or not urls:
            return cls()
        index = urls.index(opts.url) if opts.url in urls else 0
        size = 'small' if opts.prefer_small_media is True else 'large' if opts.prefer_large_media is True else 'auto'
        return cls(index=index, size=size, above=opts.show_above_text is True, page=index // PAGE)

    def change(self, value, post, urls):
        if value == 'keep':
            return self.original(post, urls)
        if value == 'off':
            return replace(self, mode='off')
        if value in ('auto', 'small', 'large'):
            return replace(self, mode='custom', size=value)
        if value in ('above', 'below'):
            return replace(self, mode='custom', above=value == 'above')
        if value[1:].isascii() and value[1:].isdigit() and len(value) <= 6:
            n = int(value[1:])
            if value.startswith('u') and n < len(urls):
                return replace(self, mode='custom', index=n, page=n // PAGE)
            if value.startswith('p') and n * PAGE < len(urls):
                return replace(self, page=n)
        raise ValueError('Unknown preview option')

    def options(self, post, urls):
        if self.mode == 'off' or not urls:
            return LinkPreviewOptions(is_disabled=True)
        if self.mode == 'keep':
            opts = post.link_preview_options
            if opts and opts.is_disabled is True:
                return LinkPreviewOptions(is_disabled=True)
            # Pin the original URL so the review's link to the post never wins.
            url = (opts and opts.url) or urls[0]
        else:
            url = urls[self.index]
        return LinkPreviewOptions(url=url, is_disabled=False, prefer_small_media=self.size == 'small',
                                  prefer_large_media=self.size == 'large', show_above_text=self.above)

    def rows(self, urls, button):
        def option(label, code, selected=False):
            return button(('✓ ' if selected else '') + label, code)

        start = self.page * PAGE
        rows = []
        for i, url in enumerate(urls[start:start + PAGE], start):
            label = url.split('://', 1)[1]
            if len(label) > 42:
                label = label[:27] + '…' + label[-12:]
            rows.append([option(f'{i + 1}. {label}', f'u{i}', self.mode == 'custom' and self.index == i)])
        nav = []
        if start:
            nav.append(option('← Назад', f'p{self.page - 1}'))
        if start + PAGE < len(urls):
            nav.append(option('Ещё ссылки →', f'p{self.page + 1}'))
        if nav:
            rows.append(nav)
        rows.append([option('Как сейчас', 'keep', self.mode == 'keep'),
                     option('Без превью', 'off', self.mode == 'off')])
        if self.mode != 'off':
            rows.append([option(label, code, self.size == code) for label, code in
                         [('Авто', 'auto'), ('Малое', 'small'), ('Большое', 'large')]])
            rows.append([option('Над текстом', 'above', self.above), option('Под текстом', 'below', not self.above)])
        return rows
