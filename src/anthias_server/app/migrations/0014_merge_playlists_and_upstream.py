from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ('anthias_app', '0010_nest_root_playlists_in_default'),
        ('anthias_app', '0013_asset_touch_home'),
    ]

    operations: list[migrations.operations.base.Operation] = []
