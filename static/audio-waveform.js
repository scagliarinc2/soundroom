(() => {
    const canvases = Array.from(document.querySelectorAll('[data-audio-waveform]'));
    const AudioContextConstructor = window.AudioContext || window.webkitAudioContext;
    if (!canvases.length || !AudioContextConstructor) return;

    const peaksByCanvas = new WeakMap();
    const audioByCanvas = new WeakMap();
    const queue = [];
    let audioContext;
    let processing = false;

    function drawWaveform(canvas, peaks, progress = 0) {
        const pixelRatio = window.devicePixelRatio || 1;
        const width = Math.max(1, Math.round(canvas.clientWidth * pixelRatio));
        const height = Math.max(1, Math.round(canvas.clientHeight * pixelRatio));
        if (canvas.width !== width || canvas.height !== height) {
            canvas.width = width;
            canvas.height = height;
        }

        const context = canvas.getContext('2d');
        if (!context) return;
        context.clearRect(0, 0, width, height);
        context.fillStyle = 'rgba(23, 25, 35, 0.16)';
        context.fillRect(0, Math.floor(height / 2), width, Math.max(1, pixelRatio));
        if (peaks) {
            const barStep = Math.max(2, Math.round(4 * pixelRatio));
            const barWidth = Math.max(1, Math.round(2 * pixelRatio));
            const barCount = Math.max(1, Math.floor(width / barStep));
            const color = getComputedStyle(canvas).getPropertyValue('--waveform-color').trim() || '#56a978';
            context.fillStyle = color;

            for (let index = 0; index < barCount; index += 1) {
                const peakIndex = Math.min(peaks.length - 1, Math.floor(index * peaks.length / barCount));
                const barHeight = Math.max(pixelRatio, peaks[peakIndex] * height * 0.88);
                const x = index * barStep;
                context.fillRect(x, (height - barHeight) / 2, barWidth, barHeight);
            }
        }

        const playheadWidth = Math.max(2, Math.round(2 * pixelRatio));
        const playheadX = Math.min(width - playheadWidth, Math.round(progress * (width - playheadWidth)));
        context.fillStyle = '#f1e4e8';
        context.fillRect(playheadX, 0, playheadWidth, height);
    }

    function getProgress(audio) {
        if (!audio || !Number.isFinite(audio.duration) || audio.duration <= 0) return 0;
        return Math.min(1, Math.max(0, audio.currentTime / audio.duration));
    }

    function renderCanvas(canvas) {
        drawWaveform(canvas, peaksByCanvas.get(canvas) || null, getProgress(audioByCanvas.get(canvas)));
    }

    function trackPlayback(canvas, audio) {
        audioByCanvas.set(canvas, audio);
        let animationFrame = null;

        const render = () => renderCanvas(canvas);
        const animate = () => {
            render();
            if (!audio.paused && !audio.ended) {
                animationFrame = requestAnimationFrame(animate);
            } else {
                animationFrame = null;
            }
        };
        const startAnimation = () => {
            if (animationFrame === null) animationFrame = requestAnimationFrame(animate);
        };
        const stopAnimation = () => {
            if (animationFrame !== null) cancelAnimationFrame(animationFrame);
            animationFrame = null;
            render();
        };

        ['timeupdate', 'seeked', 'loadedmetadata', 'durationchange'].forEach((eventName) => {
            audio.addEventListener(eventName, render);
        });
        audio.addEventListener('play', startAnimation);
        audio.addEventListener('pause', stopAnimation);
        audio.addEventListener('ended', stopAnimation);
        render();
    }

    function getPeaks(audioBuffer) {
        const peakCount = 512;
        const peaks = new Float32Array(peakCount);
        let highestPeak = 0;

        for (let index = 0; index < peakCount; index += 1) {
            const start = Math.floor(index * audioBuffer.length / peakCount);
            const end = Math.max(start + 1, Math.floor((index + 1) * audioBuffer.length / peakCount));
            let peak = 0;
            for (let channel = 0; channel < audioBuffer.numberOfChannels; channel += 1) {
                const samples = audioBuffer.getChannelData(channel);
                for (let sample = start; sample < end; sample += 1) {
                    peak = Math.max(peak, Math.abs(samples[sample]));
                }
            }
            peaks[index] = peak;
            highestPeak = Math.max(highestPeak, peak);
        }

        if (highestPeak > 0) {
            for (let index = 0; index < peaks.length; index += 1) {
                peaks[index] /= highestPeak;
            }
        }
        return peaks;
    }

    async function processQueue() {
        if (processing) return;
        processing = true;

        while (queue.length) {
            const { canvas, audio } = queue.shift();
            if (!canvas.isConnected || !audio.currentSrc && !audio.src) continue;

            try {
                audioContext ||= new AudioContextConstructor();
                const sourceUrl = new URL(audio.currentSrc || audio.src, window.location.href);
                sourceUrl.searchParams.set('waveform', '1');
                const response = await fetch(sourceUrl, { credentials: 'same-origin' });
                if (!response.ok) throw new Error('Audio could not be fetched');
                const audioBuffer = await audioContext.decodeAudioData(await response.arrayBuffer());
                const peaks = getPeaks(audioBuffer);
                peaksByCanvas.set(canvas, peaks);
                canvas.dataset.waveformState = 'ready';
                renderCanvas(canvas);
            } catch {
                canvas.dataset.waveformState = 'unavailable';
            }
        }

        processing = false;
    }

    function queueWaveform(canvas) {
        if (canvas.dataset.waveformState) return;
        const audio = canvas.closest('.sound-card, .sound-player, .upload-row')?.querySelector('audio');
        if (!audio || !(audio.currentSrc || audio.src)) {
            canvas.dataset.waveformState = 'unavailable';
            return;
        }
        canvas.dataset.waveformState = 'loading';
        trackPlayback(canvas, audio);
        queue.push({ canvas, audio });
        processQueue();
    }

    canvases.forEach((canvas) => {
        const row = canvas.closest('.upload-row, .sound-card, .sound-player');
        const audio = row?.querySelector('audio');
        const playButton = row?.querySelector('.upload-play-button, .shared-play-button');
        const timeLabel = row?.querySelector('.upload-player-time, .shared-player-time');

        if (row && audio && playButton) {
            const formatTime = (seconds) => {
                if (!Number.isFinite(seconds)) return '0:00';
                const total = Math.max(0, Math.floor(seconds));
                return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`;
            };

            const updatePlayer = () => {
                playButton.classList.toggle('is-playing', !audio.paused && !audio.ended);
                playButton.setAttribute('aria-label', audio.paused ? `Play ${row.querySelector('[aria-label^="Waveform for"]')?.getAttribute('aria-label')?.replace('Waveform for ', '') || 'sound'}` : 'Pause sound');
                if (timeLabel && Number.isFinite(audio.duration)) {
                    timeLabel.textContent = `${formatTime(audio.currentTime)} / ${formatTime(audio.duration)}`;
                }
            };

            playButton.addEventListener('click', () => {
                if (audio.paused) {
                    document.querySelectorAll('audio.sound-audio, .sound-card audio, .sound-player audio, .upload-row audio').forEach((otherAudio) => {
                        if (otherAudio !== audio) {
                            otherAudio.pause();
                            otherAudio.currentTime = 0;
                        }
                    });
                    audio.play().catch(() => {});
                } else {
                    audio.pause();
                }
            });

            canvas.addEventListener('click', (event) => {
                if (!Number.isFinite(audio.duration) || audio.duration <= 0) return;
                const bounds = canvas.getBoundingClientRect();
                const fraction = Math.min(1, Math.max(0, (event.clientX - bounds.left) / bounds.width));
                audio.currentTime = fraction * audio.duration;
                renderCanvas(canvas);
            });

            ['play', 'pause', 'ended', 'timeupdate', 'seeked', 'loadedmetadata', 'durationchange'].forEach((eventName) => {
                audio.addEventListener(eventName, updatePlayer);
            });
            updatePlayer();
        }

        renderCanvas(canvas);
    });

    if ('IntersectionObserver' in window) {
        const observer = new IntersectionObserver((entries) => {
            entries.forEach((entry) => {
                if (entry.isIntersecting) {
                    queueWaveform(entry.target);
                    observer.unobserve(entry.target);
                }
            });
        }, { rootMargin: '80px 0px' });
        canvases.forEach((canvas) => {
            const bounds = canvas.getBoundingClientRect();
            if (bounds.bottom >= -80 && bounds.top <= window.innerHeight + 80) {
                queueWaveform(canvas);
            } else {
                observer.observe(canvas);
            }
        });
    } else {
        canvases.forEach(queueWaveform);
    }

    if ('ResizeObserver' in window) {
        const resizeObserver = new ResizeObserver((entries) => {
            entries.forEach(({ target }) => renderCanvas(target));
        });
        canvases.forEach((canvas) => resizeObserver.observe(canvas));
    }
})();