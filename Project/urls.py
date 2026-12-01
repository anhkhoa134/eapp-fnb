from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

from App_Core import views as core_views
from App_Core.admin_views import demo_seed_reset_confirm

urlpatterns = [
    path('internal/control/v1/', include('App_Control.urls')),
    path('accounts/billing/', include('App_Billing.urls')),
    path('manifest.webmanifest', core_views.manifest_view, name='pwa_manifest'),
    path('sw.js', core_views.service_worker_view, name='pwa_service_worker'),
    path('offline/', core_views.offline_view, name='pwa_offline'),
    path('robots.txt', core_views.robots_txt_view, name='pwa_robots'),
    path('sitemap.xml', core_views.sitemap_xml_view, name='pwa_sitemap'),
    path('llms.txt', core_views.llms_txt_view, name='pwa_llms'),
    path(
        f'{settings.REAL_ADMIN_PATH}demo-seed-reset/',
        admin.site.admin_view(demo_seed_reset_confirm),
        name='admin_demo_seed_reset',
    ),
    path(settings.REAL_ADMIN_PATH, admin.site.urls),
    path('accounts/', include(('App_Accounts.urls', 'App_Accounts'), namespace='App_Accounts')),
    path('api/pos/', include(('App_Sales.api_urls', 'App_Sales_API'), namespace='App_Sales_API')),
    path('api/public/', include(('App_Public.api_urls', 'App_Public_API'), namespace='App_Public_API')),
    path('quanly/', include(('App_Quanly.urls', 'App_Quanly'), namespace='App_Quanly')),
    path('', include(('App_Sales.urls', 'App_Sales'), namespace='App_Sales')),
    path('', include(('App_Public.urls', 'App_Public'), namespace='App_Public')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

handler404 = 'App_Core.views.redirect_not_found'
handler403 = 'App_Core.views.permission_denied_view'
