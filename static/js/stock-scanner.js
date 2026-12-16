(() => {
    const root = document.getElementById('stockCodeScanner');
    if (!root) return;
    const byId = id => document.getElementById(id);
    const codeInput = byId('stock-code-input');
    const itemSelect = byId(root.dataset.itemSelect || 'catalog_item_id');
    const status = byId('stock-scan-status');
    const cameraButton = byId('start-stock-camera');
    const cameraPanel = byId('stock-camera-panel');
    const video = byId('stock-camera-video');
    const manualLookup = byId('lookup-stock-code');
    const stopButton = byId('stop-stock-camera');
    const productSearch = byId('stock-product-search');
    const googleLink = byId('search-stock-google');
    const productUrl = byId('stock-product-url');
    const readProductButton = byId('read-stock-product');
    const productReview = byId('stock-new-item-review');
    const newItemFields = byId('stock-new-item-fields');
    const createCatalogFlag = byId('create-catalog-item');
    const verifyCheckbox = document.querySelector('[name="verify_new_item"]');
    const sourceField = byId('new-product-source');
    const submitButton = byId('receive-submit');
    if (![codeInput, itemSelect, status, cameraButton, cameraPanel, video, manualLookup,
          stopButton, productSearch, googleLink, productUrl, readProductButton,
          productReview, newItemFields, createCatalogFlag, verifyCheckbox, sourceField, submitButton].every(Boolean)) return;

    let cameraStream = null;
    let detector = null;
    let frameRequest = null;
    let scanning = false;
    let detecting = false;
    let scannedCode = '';
    let lastScannedLot = '';
    let lastScannedExpiry = '';

    function gs1DateToInput(value) {
        const raw = String(value || '').trim();
        if (/^\d{4}-\d{2}-\d{2}$/.test(raw)) return raw;
        if (!/^\d{6}$/.test(raw)) return '';
        const currentYear = new Date().getFullYear();
        const yy = Number(raw.slice(0, 2));
        let year = Math.floor(currentYear / 100) * 100 + yy;
        if (year - currentYear > 50) year -= 100;
        else if (currentYear - year > 49) year += 100;
        const month = Number(raw.slice(2, 4));
        let day = Number(raw.slice(4, 6));
        if (month < 1 || month > 12 || day > 31) return '';
        if (day === 0) day = new Date(year, month, 0).getDate();
        const parsed = new Date(year, month - 1, day);
        if (parsed.getFullYear() !== year || parsed.getMonth() !== month - 1 || parsed.getDate() !== day) return '';
        return `${year}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
    }

    function parseScanPayload(raw) {
        const value = (raw || '').trim();
        const scan = { code: '', lot: '', expiry: '', pageUrl: '' };
        if (!value) return scan;
        try {
            const object = JSON.parse(value);
            if (object && typeof object === 'object') {
                scan.code = String(object.barcode || object.gtin || object.sku || object.item_code || object.code || object['01'] || '').trim();
                scan.lot = String(object.lot || object.batch || object.lot_number || object.batch_number || object['10'] || '').trim();
                scan.expiry = gs1DateToInput(object.expiry_date || object.expiration_date || object.expiry || object.use_by || object['17'] || '');
                scan.pageUrl = String(object.product_url || object.url || '').trim();
                if (scan.code || scan.lot || scan.expiry || scan.pageUrl) return scan;
            }
        } catch (_) {}
        try {
            const url = new URL(value);
            if (url.protocol === 'http:' || url.protocol === 'https:') {
                scan.pageUrl = value;
                const parts = url.pathname.split('/').filter(Boolean);
                for (let i = 0; i < parts.length - 1; i++) {
                    if (parts[i] === '01') scan.code = parts[i + 1];
                    if (parts[i] === '10') scan.lot = parts[i + 1];
                    if (parts[i] === '17') scan.expiry = gs1DateToInput(parts[i + 1]);
                }
                scan.code = scan.code || url.searchParams.get('barcode') || url.searchParams.get('gtin') || url.searchParams.get('sku') || url.searchParams.get('code') || '';
                scan.lot = scan.lot || url.searchParams.get('10') || url.searchParams.get('lot') || '';
                scan.expiry = scan.expiry || gs1DateToInput(url.searchParams.get('17') || url.searchParams.get('expiry') || '');
                return scan;
            }
        } catch (_) {}

        const data = value.replace(/^\][A-Za-z0-9]{2}/, '');
        const gtin = data.match(/\(01\)(\d{14})/) || data.match(/(?:^|\x1d)01(\d{14})/);
        if (gtin) scan.code = gtin[1];
        const withoutGtin = data.replace(/\(01\)\d{14}/, '').replace(/(?:^|\x1d)01\d{14}/, '');
        const expiryMatch = withoutGtin.match(/\(17\)(\d{6})/) || withoutGtin.match(/17(\d{6})/);
        if (expiryMatch) scan.expiry = gs1DateToInput(expiryMatch[1]);
        let remaining = withoutGtin.replace(/\(17\)\d{6}/, '').replace(/17\d{6}/, '');
        const lotMatch = remaining.match(/\(10\)([^()\x1d]{1,20})/) ||
            remaining.match(/(?:^|\x1d)10([^\x1d]{1,20})/) || remaining.match(/10([^\x1d]{1,20})$/);
        if (lotMatch) scan.lot = lotMatch[1].trim();
        if (!scan.code && !scan.lot && !scan.expiry) scan.code = value;
        return scan;
    }

    function fillDeliveryFieldsFromScan(scan) {
        const lotField = byId('lot_number');
        const expiryField = byId('expiry_date');
        if (lastScannedLot && lotField.value === lastScannedLot) lotField.value = '';
        if (lastScannedExpiry && expiryField.value === lastScannedExpiry) expiryField.value = '';
        lastScannedLot = scan.lot || '';
        lastScannedExpiry = scan.expiry || '';
        if (scan.lot) lotField.value = scan.lot;
        if (scan.expiry) expiryField.value = scan.expiry;
    }

    function scannedDetailNote(scan) {
        const details = [];
        if (scan.lot) details.push(`lot ${scan.lot}`);
        if (scan.expiry) details.push(`expiry ${scan.expiry}`);
        return details.length ? ` Also read ${details.join(' and ')}; please verify against the package.` : '';
    }

    function setNewItemMode(enabled) {
        productReview.hidden = !enabled;
        newItemFields.disabled = !enabled;
        itemSelect.disabled = enabled;
        itemSelect.required = !enabled;
        createCatalogFlag.value = enabled ? 'on' : '';
        if (!enabled) verifyCheckbox.checked = false;
        submitButton.textContent = enabled ? 'Confirm item and record receipt' : 'Record receipt';
    }

    function clearProductDraft() {
        ['new_name', 'new_sku', 'new_barcode', 'new_manufacturer',
         'new_description', 'new_pack_size'].forEach(id => { byId(id).value = ''; });
        byId('new_category').value = '';
        byId('new_unit').value = 'each';
        byId('stock-product-description').textContent = '';
        byId('stock-product-source').textContent = '';
        byId('stock-product-match-warning').hidden = true;
        sourceField.value = '';
    }

    function showGoogleSearch(code, directPageUrl = '') {
        setNewItemMode(false);
        clearProductDraft();
        itemSelect.value = '';
        scannedCode = code;
        if (directPageUrl) productUrl.value = directPageUrl;
        const googleQuery = `${code || directPageUrl} product manufacturer`;
        googleLink.href = `https://www.google.com/search?q=${encodeURIComponent(googleQuery)}`;
        productSearch.hidden = false;
        status.textContent = 'This code is not in our catalog. Search for the product page, then paste its link here.';
        status.dataset.state = 'warning';
    }

    async function lookupCode(raw) {
        const scan = parseScanPayload(raw);
        fillDeliveryFieldsFromScan(scan);
        if (!scan.code) {
            if (scan.pageUrl) {
                showGoogleSearch('', scan.pageUrl);
                status.textContent = `This QR code contains a product link. Choose Read product details, or search Google for another page.${scannedDetailNote(scan)}`;
                return;
            }
            if (scan.lot || scan.expiry) {
                status.textContent = `Read ${[scan.lot ? `lot ${scan.lot}` : '', scan.expiry ? `expiry ${scan.expiry}` : ''].filter(Boolean).join(' and ')}. Select the catalog item manually and verify these details.`;
                status.dataset.state = 'success';
                return;
            }
            status.textContent = 'No product identifier was found. Select the catalog item manually.';
            status.dataset.state = 'error';
            return;
        }
        scannedCode = scan.code;
        productSearch.hidden = true;
        status.textContent = 'Checking the stock catalog...';
        status.dataset.state = '';
        try {
            const response = await fetch(`${root.dataset.lookupUrl}?code=${encodeURIComponent(scan.code)}`, {
                credentials: 'same-origin', headers: { 'Accept': 'application/json' }
            });
            const result = await response.json();
            if (response.ok && result.found) {
                setNewItemMode(false);
                itemSelect.value = String(result.id);
                itemSelect.dispatchEvent(new Event('change', { bubbles: true }));
                status.textContent = `Found in stock catalog: ${result.name} (${result.sku}) · ${result.unit}.${scannedDetailNote(scan)}`;
                status.dataset.state = 'success';
                return;
            }
            if (response.status === 404) {
                showGoogleSearch(scan.code, scan.pageUrl);
                status.textContent = `This code is not in our catalog. Search for the product page, then paste its link here.${scannedDetailNote(scan)}`;
                return;
            }
            throw new Error(result.message || 'The catalog lookup could not be completed.');
        } catch (error) {
            status.textContent = `${error.message || 'Could not search the stock catalog.'}${scannedDetailNote(scan)}`;
            status.dataset.state = 'error';
        }
    }
    manualLookup.addEventListener('click', () => lookupCode(codeInput.value));
    itemSelect.addEventListener('change', () => {
        if (itemSelect.value && !createCatalogFlag.value) {
            productSearch.hidden = true;
            status.textContent = 'Existing catalog item selected for this delivery.';
            status.dataset.state = 'success';
        }
    });
    codeInput.addEventListener('keydown', event => {
        if (event.key === 'Enter') {
            event.preventDefault();
            lookupCode(codeInput.value);
        }
    });

    byId('use-existing-stock-item').addEventListener('click', () => {
        setNewItemMode(false);
        itemSelect.value = '';
        productReview.hidden = true;
        productSearch.hidden = false;
        itemSelect.focus();
    });

    function setDraftField(id, value) {
        const field = byId(id);
        if (field && value) field.value = String(value).slice(0, field.maxLength > 0 ? field.maxLength : 200);
    }

    async function readProductPage() {
        const url = productUrl.value.trim();
        if (!url) {
            status.textContent = 'Paste the manufacturer or supplier product page link first.';
            status.dataset.state = 'error';
            productUrl.focus();
            return;
        }
        status.textContent = 'Reading the public product page...';
        status.dataset.state = '';
        readProductButton.disabled = true;
        try {
            const csrfToken = document.querySelector('input[name="csrf_token"]')?.value || '';
            const response = await fetch(root.dataset.productDraftUrl, {
                method: 'POST', credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json', 'Accept': 'application/json', 'X-CSRFToken': csrfToken },
                body: JSON.stringify({ url, code: scannedCode })
            });
            const result = await response.json();
            if (!response.ok || !result.found) throw new Error(result.message || 'Could not read product details.');
            const product = result.product;
            setDraftField('new_name', product.name);
            setDraftField('new_sku', product.sku || scannedCode);
            setDraftField('new_barcode', product.barcode || scannedCode);
            setDraftField('new_manufacturer', product.manufacturer);
            setDraftField('new_description', product.description);
            setDraftField('new_pack_size', product.size);
            setDraftField('new_unit', 'each');
            const category = byId('new_category');
            category.value = [...category.options].some(option => option.value === product.category)
                ? product.category : '';
            byId('stock-product-description').textContent = product.code_match
                ? 'The product page includes a code matching the scan.'
                : 'Review this page carefully; its structured product data did not confirm the scanned code.';
            byId('stock-product-match-warning').hidden = Boolean(product.code_match);
            byId('stock-product-source').replaceChildren(
                document.createTextNode('Product details read from '),
                Object.assign(document.createElement('a'), {
                    href: product.source_url, textContent: product.source_host || product.source_url,
                    target: '_blank', rel: 'noopener noreferrer'
                })
            );
            sourceField.value = product.source_url;
            setNewItemMode(true);
            verifyCheckbox.checked = false;
            productSearch.hidden = true;
            status.textContent = 'Product details are ready for staff review. Check every field before confirming.';
            status.dataset.state = 'success';
            productReview.scrollIntoView({ behavior: 'smooth', block: 'center' });
        } catch (error) {
            status.textContent = error.message || 'Could not read that product page.';
            status.dataset.state = 'error';
        } finally {
            readProductButton.disabled = false;
        }
    }
    readProductButton.addEventListener('click', readProductPage);
    productUrl.addEventListener('keydown', event => {
        if (event.key === 'Enter') {
            event.preventDefault();
            readProductPage();
        }
    });

    function stopCamera() {
        scanning = false;
        if (frameRequest) cancelAnimationFrame(frameRequest);
        if (cameraStream) cameraStream.getTracks().forEach(track => track.stop());
        cameraStream = null;
        video.srcObject = null;
        cameraPanel.hidden = true;
        cameraButton.disabled = false;
    }
    stopButton.addEventListener('click', stopCamera);

    cameraButton.addEventListener('click', async () => {
        if (!('BarcodeDetector' in window) || typeof BarcodeDetector.getSupportedFormats !== 'function') {
            status.textContent = 'Camera scanning is not available in this browser. Use a USB scanner or enter the code.';
            status.dataset.state = 'error';
            return;
        }
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
            status.textContent = 'Camera access requires a secure page. Use localhost or HTTPS, or use a USB scanner.';
            status.dataset.state = 'error';
            return;
        }
        try {
            const supported = await BarcodeDetector.getSupportedFormats();
            const wanted = ['qr_code', 'code_128', 'code_39', 'ean_13', 'ean_8', 'upc_a', 'upc_e', 'itf', 'data_matrix', 'pdf417'];
            const formats = wanted.filter(format => supported.includes(format));
            if (!formats.length) throw new Error('This browser does not support barcode or QR camera scanning. Use a USB scanner or enter the code.');
            detector = new BarcodeDetector({ formats });
            cameraStream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: 'environment' } }, audio: false });
            video.srcObject = cameraStream;
            cameraPanel.hidden = false;
            await video.play();
            cameraButton.disabled = true;
            scanning = true;
            status.textContent = 'Point the camera at the item barcode or QR code.';
            status.dataset.state = '';
            const scanFrame = async () => {
                if (!scanning) return;
                if (!detecting && video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) {
                    detecting = true;
                    try {
                        const codes = await detector.detect(video);
                        if (codes.length && codes[0].rawValue) {
                            const raw = codes[0].rawValue;
                            codeInput.value = raw;
                            stopCamera();
                            await lookupCode(raw);
                            return;
                        }
                    } catch (_) {
                        stopCamera();
                        status.textContent = 'Could not read that code. Try again or use a USB scanner.';
                        status.dataset.state = 'error';
                        return;
                    } finally {
                        detecting = false;
                    }
                }
                frameRequest = requestAnimationFrame(scanFrame);
            };
            frameRequest = requestAnimationFrame(scanFrame);
        } catch (error) {
            stopCamera();
            status.textContent = error.message || 'Camera permission was denied or no camera is available.';
            status.dataset.state = 'error';
        }
    });

    if (root.dataset.newMode === 'true') setNewItemMode(true);
})();
