# GSRLE HTML ver - MSX画像ビューア & 変換ツール (ブラウザ版)

[GSRLE HTML(HTML版 MSX GRAPHICS Viewer) の WEBページ](GSRLE/html/)

[ソースコード](https://github.com/uniskie/MSX_MISC_TOOLS/tree/main/GSRLE/html/)

# MSX LOGO リファレンスデザイン表示

[MSX LOGO リファレンスデザイン表示 の WEBページ](MSXLOGO/msxlogo.html)

[ソースコード](https://github.com/uniskie/MSX_MISC_TOOLS/tree/main/MSXLOGO/msxlogo.html)

# おまけ：Bz用パレット変換ツール

[ブラウザで実行](BzTool/palette.html)

[ソースファイル](https://github.com/uniskie/MSX_MISC_TOOLS/tree/main/BinaryEditorBz_for_MSX/palette.html)

javascript対応ブラウザで使用してください。  
ちゃんとテストしてません。  

対応パレットは
- SFC16bit(RGB555)パレット
- MSX16bit(RGB333)パレット

対応形式は
- 16ビット値リスト
- 8ビット値リスト（ダンプ）

が選べます。

ダンプリストの場合は、アドレス部と文字表示部は取り除いてください。  
（バイナリエディタによってダンプリストのフォーマットがまちまちなので）

# 記事一覧

## ドキュメント一覧

{% assign dirs_str = "" %}
{% for p in site.pages %}
{% if p.path contains ".md" and p.url != page.url and p.dir %}
{% assign dirs_str = dirs_str | append: p.dir | append: "|" %}
{% endif %}
{% endfor %}
{% if dirs_str != "" %}
{% assign dirs = dirs_str | split: "|" | uniq | sort %}
{% for d in dirs %}
{% if d != "" %}
{% if d == "/" %}
### トップ階層
{% else %}
### {{ d | remove_first: "/" }}
{% endif %}
{% for p in site.pages %}
{% if p.path contains ".md" and p.url != page.url and p.dir == d %}
- [{{ p.title | default: p.name }}]({{ p.url | relative_url }})
{% endif %}
{% endfor %}
{% endif %}
{% endfor %}
{% endif %}

## リポジトリ

<https://github.com/uniskie/MSX_MISC_TOOLS/tree/main>

by uniskie 2002-2026
