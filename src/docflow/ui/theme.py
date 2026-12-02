"""One shared theme for the workspace and top-level Qt dialogs."""
from pathlib import Path
import os,sys
from PySide6.QtGui import QFontDatabase,QPalette,QColor
from functools import lru_cache
from PySide6.QtWidgets import QApplication
COLORS = {
    'background': '#090F12',
    'rail': '#0D1519',
    'surface': '#121C20',
    'raised': '#172429',
    'input': '#10191D',
    'table': '#121C20',
    'alternate': '#142025',
    'border': '#34434A',
    'text': '#F5F8F2',
    'muted': '#B3C0B7',
    'accent': '#CBFF55',
    'accentText': '#111B10',
    'accentHover': '#DDFF92',
    'focus': '#CBFF55',
    'error': '#FFB4A4',
    'success': '#7FE6D0',
    'warning': '#EFC98B',
    'info': '#A5D9E3',
    'selection': '#293C34',
    'journalSelection': '#30483A',
    'disabled': '#84918C',
    'controlBorder': '#667977',
    'pressed': '#B5E849',
    'paper': '#F4F3E9',
    'paperText': '#1C2521',
    'paperFocus': '#467326',
}
@lru_cache(maxsize=1)
def stylesheet():
 result=Path(__file__).with_name('theme.qss').read_text(encoding='utf-8')
 for key,value in COLORS.items():result=result.replace('@'+key+'@',value)
 return result
def apply_theme(app=None):
 app=app or QApplication.instance()
 # Qt's Windows offscreen plugin starts with no system font database.
 # Load installed fonts for meaningful automated geometry; do not bundle fonts.
 if app and sys.platform=='win32' and app.platformName()=='offscreen' and not QFontDatabase.families():
  folder=Path(os.environ.get('SYSTEMROOT','C:/Windows'))/'Fonts'
  for name in ('segoeui.ttf','segoeuib.ttf','arial.ttf'):
   if (folder/name).is_file():QFontDatabase.addApplicationFont(str(folder/name))
 if app and app.property('docflow_shared_theme')!=stylesheet():
  palette=QPalette()
  for role,key in [('Window','background'),('WindowText','text'),('Base','input'),('AlternateBase','alternate'),('Text','text'),('Button','raised'),('ButtonText','text'),('Highlight','selection'),('HighlightedText','text'),('ToolTipBase','raised'),('ToolTipText','text'),('PlaceholderText','muted'),('Link','accent')]:
   palette.setColor(getattr(QPalette.ColorRole,role),QColor(COLORS[key]))
  palette.setColor(QPalette.ColorGroup.Disabled,QPalette.ColorRole.Text,QColor(COLORS['disabled']))
  palette.setColor(QPalette.ColorGroup.Disabled,QPalette.ColorRole.ButtonText,QColor(COLORS['disabled']))
  app.setPalette(palette);app.setStyleSheet(stylesheet());app.setProperty('docflow_shared_theme',stylesheet())
