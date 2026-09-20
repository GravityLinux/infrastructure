function handler(event) {
    var request = event.request;
    if (request.headers.host.value === 'install.gravitylinux.org') {
        if (request.uri !== '/' && request.uri !== '/index.sh') {
            return {statusCode: 404, statusDescription: 'Not Found'};
        }
        return {
            statusCode: 302,
            statusDescription: 'Found',
            headers: {
                location: {value: 'https://cdn.gravitylinux.org/index.sh'},
                'cache-control': {value: 'no-store'}
            }
        };
    }
    return request;
}
