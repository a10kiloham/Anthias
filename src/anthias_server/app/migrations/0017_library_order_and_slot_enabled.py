from django.db import migrations, models


def forwards(apps, schema_editor):
    """Move the data to the Assets-page model.

    - ``library_order`` starts out as the order the Schedule page
      showed: enabled rows by play order, then the rest by name.
    - An asset that is disabled today does not play, wherever it is
      listed. From here on "plays" means "holds a slot", so its slots
      go and the asset stays in the library, still disabled.
    - A playlist with no parent is given a slot in the Default
      playlist, where the Assets page lists top-level playlists.
    """
    Asset = apps.get_model('anthias_app', 'Asset')
    Playlist = apps.get_model('anthias_app', 'Playlist')
    PlaylistItem = apps.get_model('anthias_app', 'PlaylistItem')

    ordered = sorted(
        Asset.objects.all(),
        key=lambda a: (
            not a.is_enabled,
            a.play_order if a.is_enabled else 0,
            (a.name or '').lower(),
            a.asset_id,
        ),
    )
    for index, asset in enumerate(ordered):
        if asset.library_order != index:
            Asset.objects.filter(pk=asset.pk).update(library_order=index)

    PlaylistItem.objects.filter(asset__is_enabled=False).delete()

    default = Playlist.objects.filter(is_default=True).first()
    if default is None:
        return
    parented = set(
        PlaylistItem.objects.filter(
            child_playlist__isnull=False
        ).values_list('child_playlist_id', flat=True)
    )
    last = (
        PlaylistItem.objects.filter(playlist=default)
        .order_by('-position')
        .first()
    )
    position = last.position + 1 if last else 0
    for playlist in Playlist.objects.filter(is_default=False).order_by(
        'position', 'playlist_id'
    ):
        if playlist.playlist_id in parented:
            continue
        PlaylistItem.objects.create(
            playlist=default, child_playlist=playlist, position=position
        )
        position += 1


class Migration(migrations.Migration):
    dependencies = [
        ('anthias_app', '0016_playlist_item_overrides'),
    ]

    operations = [
        migrations.AddField(
            model_name='asset',
            name='library_order',
            field=models.IntegerField(default=0),
        ),
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
