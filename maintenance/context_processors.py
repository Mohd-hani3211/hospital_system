from . import selectors


def maintenance_sidebar_counts(request):
    return selectors.get_sidebar_counts(user=getattr(request, 'user', None))
